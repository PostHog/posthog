from dataclasses import field
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, frozen, incremental_field


@frozen
class GitBookEndpointConfig:
    name: str
    # Path relative to the API base URL. Fan-out endpoints carry a single `{parent_id}`
    # placeholder resolved per parent organization or space.
    path: str
    # Fan-out parent resource. Organizations come straight from `/orgs`; spaces, sites, teams and
    # change requests are enumerated per organization via `/orgs/{id}/<parent>`. Site- and
    # team-scoped paths also carry an `{organization_id}` placeholder, and change-request-scoped
    # paths a `{space_id}` placeholder, bound from the parent row.
    parent: Optional[Literal["organization", "space", "site", "team", "change_request"]] = None
    # When set, the parent's id is injected into every row under this column so rows from
    # different parents stay distinguishable (and usable in composite primary keys). Site- and
    # team-scoped rows also get `organization_id`.
    parent_id_key: Optional[str] = None
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # False for endpoints that return their whole collection in one response and take no `limit`.
    paginated: bool = True
    # Extra query params sent on every request to the endpoint. Only space-, site-, team- and
    # change-request-scoped endpoints apply them.
    params: dict[str, Any] = field(default_factory=dict)
    data_selector: str = "items"
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Query param that filters rows server-side to at or after the incremental watermark.
    incremental_param: Optional[str] = None
    sort_mode: Literal["asc", "desc"] = "asc"
    should_sync_default: bool = True


# GitBook REST API v1 list endpoints (https://gitbook.com/docs/developers). All are full refresh
# except `site_answers` and `site_findings`: per the published OpenAPI spec, they are the only list
# endpoints whose timestamp filters (`from`, `updatedAfter`) restrict the rows returned. `site_questions` also takes `from`, but
# there it only narrows the embedded stats, not which questions are listed.
#
# Primary keys: space and collection ids are globally addressable (`/spaces/{id}`,
# `/collections/{id}`), so `id` alone is safe there. Member ids are user ids (the same user can
# belong to several organizations) and the uniqueness scope of site/team ids is undocumented, so
# those use a composite key with the injected parent id. Change request `id` scope is also
# undocumented (`number` is explicitly per space), so it pairs with the row's own `space` field.
GITBOOK_ENDPOINTS: dict[str, GitBookEndpointConfig] = {
    "organizations": GitBookEndpointConfig(name="organizations", path="/orgs"),
    "spaces": GitBookEndpointConfig(name="spaces", path="/orgs/{parent_id}/spaces", parent="organization"),
    "collections": GitBookEndpointConfig(
        name="collections", path="/orgs/{parent_id}/collections", parent="organization"
    ),
    "sites": GitBookEndpointConfig(
        name="sites",
        path="/orgs/{parent_id}/sites",
        parent="organization",
        parent_id_key="organization_id",
        primary_keys=["organization_id", "id"],
    ),
    "members": GitBookEndpointConfig(
        name="members",
        path="/orgs/{parent_id}/members",
        parent="organization",
        parent_id_key="organization_id",
        primary_keys=["organization_id", "id"],
    ),
    "teams": GitBookEndpointConfig(
        name="teams",
        path="/orgs/{parent_id}/teams",
        parent="organization",
        parent_id_key="organization_id",
        primary_keys=["organization_id", "id"],
    ),
    "change_requests": GitBookEndpointConfig(
        name="change_requests",
        path="/orgs/{parent_id}/change-requests",
        parent="organization",
        parent_id_key="organization_id",
        primary_keys=["space", "id"],
    ),
    "comments": GitBookEndpointConfig(
        name="comments",
        path="/spaces/{parent_id}/comments",
        parent="space",
        parent_id_key="space_id",
        primary_keys=["space_id", "id"],
    ),
    # The page tree of each space's current revision, flattened to one row per page. The endpoint
    # returns the whole tree in one `{"pages": [...]}` response with no pagination. Page ids are
    # only documented as unique within a revision, so they pair with the space id.
    "pages": GitBookEndpointConfig(
        name="pages",
        path="/spaces/{parent_id}/content/pages",
        parent="space",
        parent_id_key="space_id",
        primary_keys=["space_id", "id"],
        paginated=False,
        data_selector="pages",
    ),
    "site_questions": GitBookEndpointConfig(
        name="site_questions",
        path="/orgs/{organization_id}/sites/{parent_id}/questions",
        parent="site",
        parent_id_key="site_id",
        primary_keys=["organization_id", "site_id", "id"],
        partition_key="createdAt",
    ),
    # The API does not document the order of answers, and rows arrive grouped per site, so
    # `sort_mode="desc"` makes the pipeline persist the watermark only when a sync completes.
    # `from` is inclusive, so the boundary row is re-pulled and the merge dedupes it.
    "site_answers": GitBookEndpointConfig(
        name="site_answers",
        path="/orgs/{organization_id}/sites/{parent_id}/answers",
        parent="site",
        parent_id_key="site_id",
        primary_keys=["organization_id", "site_id", "id"],
        partition_key="createdAt",
        incremental_fields=[incremental_field("createdAt")],
        incremental_param="from",
        sort_mode="desc",
    ),
    # The API lists findings newest-updated first, grouped per site, so as with `site_answers` the
    # watermark is persisted only when a sync completes. `updatedAfter` is inclusive.
    "site_findings": GitBookEndpointConfig(
        name="site_findings",
        path="/orgs/{organization_id}/sites/{parent_id}/findings",
        parent="site",
        parent_id_key="site_id",
        primary_keys=["organization_id", "site_id", "id"],
        partition_key="createdAt",
        incremental_fields=[incremental_field("updatedAt")],
        incremental_param="updatedAfter",
        sort_mode="desc",
    ),
    # Links between a site and the spaces it publishes. The embedded `space` object's id is lifted
    # to a top-level `space_id` column so the table joins to `spaces`.
    "site_spaces": GitBookEndpointConfig(
        name="site_spaces",
        path="/orgs/{organization_id}/sites/{parent_id}/site-spaces",
        parent="site",
        parent_id_key="site_id",
        primary_keys=["organization_id", "site_id", "id"],
    ),
    # Site scan history, the runs that produce `site_findings`. The endpoint has no timestamp filter.
    "site_scans": GitBookEndpointConfig(
        name="site_scans",
        path="/orgs/{organization_id}/sites/{parent_id}/scans",
        parent="site",
        parent_id_key="site_id",
        primary_keys=["organization_id", "site_id", "id"],
        partition_key="createdAt",
    ),
    # Files and assets uploaded to each space's current revision, without their download URLs. File
    # ids are only documented within a revision, so they pair with the space id.
    "files": GitBookEndpointConfig(
        name="files",
        path="/spaces/{parent_id}/content/files",
        parent="space",
        parent_id_key="space_id",
        primary_keys=["space_id", "id"],
    ),
    # Change request children fan out over every change request in every status, so they cost one
    # request per change request each sync and are off by default. Review comments are requested as
    # markdown, which carries no content tokens.
    "change_request_reviews": GitBookEndpointConfig(
        name="change_request_reviews",
        path="/spaces/{space_id}/change-requests/{parent_id}/reviews",
        parent="change_request",
        parent_id_key="change_request_id",
        primary_keys=["space_id", "change_request_id", "id"],
        partition_key="createdAt",
        params={"format": "markdown"},
        should_sync_default=False,
    ),
    # The semantic diff of each change request against its base, one row per changed page, file,
    # reusable content, tag or variable set. Changes have no id, so `subject_id` is lifted from the
    # changed object. The endpoint is not paginated and returns 10 changes unless `limit` is raised;
    # it documents no maximum. A truncated diff is requested again with a larger limit, and
    # `omitted_changes` counts what GitBook still left out.
    "change_request_changes": GitBookEndpointConfig(
        name="change_request_changes",
        path="/spaces/{space_id}/change-requests/{parent_id}/changes",
        parent="change_request",
        parent_id_key="change_request_id",
        primary_keys=["space_id", "change_request_id", "type", "subject_id"],
        paginated=False,
        params={"limit": 1000},
        data_selector="changes",
        should_sync_default=False,
    ),
    # Team membership rows nest the user under `organization.user`; its id is lifted to a top-level
    # `user_id` column so it can key the table.
    "team_members": GitBookEndpointConfig(
        name="team_members",
        path="/orgs/{organization_id}/teams/{parent_id}/members",
        parent="team",
        parent_id_key="team_id",
        primary_keys=["organization_id", "team_id", "user_id"],
    ),
}

ENDPOINTS = tuple(GITBOOK_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in GITBOOK_ENDPOINTS.items() if config.incremental_fields
}
