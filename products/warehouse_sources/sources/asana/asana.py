import time
import dataclasses
from typing import Any, Optional

from products.warehouse_sources.sources.asana.settings import ASANA_ENDPOINTS, AsanaEndpointConfig, FanOut
from products.warehouse_sources.sources.sdk import (
    EndpointResource,
    JSONResponsePaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    frozen,
    make_tracked_session,
    rename_parent_fields,
    rest_api_resources,
    validate_via_probe,
)

ASANA_BASE_URL = "https://app.asana.com/api/1.0"
# Asana caps list pages at 100 items.
PAGE_SIZE = 100

# Asana list responses carry the next-page link in the body under `next_page.uri` (a self-contained
# absolute URL). A null `next_page` ends pagination.
NEXT_URL_PATH = "next_page.uri"

# The `offset` Asana embeds in `next_page.uri` is a token that stops working about 15 minutes after
# it was issued (observed: a 400 Bad Request once replayed past that window). A resumable sync can
# save that link and only replay it later — a worker hand-off during a deploy, or an activity retry
# after a crash, easily take longer than that against Redis's 24h resume-state TTL. Below this age
# we treat the saved paginator state as unusable and start the resource's pagination over instead of
# replaying a link Asana will reject; the merge dedupes on `gid`, so re-fetching costs extra requests
# but loses no data.
PAGINATION_STATE_MAX_AGE_SECONDS = 600


@dataclasses.dataclass(frozen=False)
class AsanaResumeConfig:
    # Legacy fields from the hand-rolled fan-out. Kept (now with defaults) so state saved by the
    # previous implementation still deserializes via `ResumableSourceManager._load_json`.
    remaining_urls: list[str] = dataclasses.field(default_factory=list)
    current_url: Optional[str] = None
    # Framework paginator / fan-out resume snapshot for the current endpoint. When only the legacy
    # fields are present (old saved state) this is None and that part of the sync starts fresh —
    # a re-fetch, which the merge dedupes on `gid`.
    paginator_state: Optional[dict[str, Any]] = None
    # When `paginator_state` was saved (`time.time()`), so a resume older than
    # `PAGINATION_STATE_MAX_AGE_SECONDS` can be told apart from a fresh one. Defaults to 0.0 (always
    # stale) so state saved before this field existed is never replayed as if it were fresh.
    saved_at: float = 0.0


def _paginator() -> JSONResponsePaginator:
    return JSONResponsePaginator(next_url_path=NEXT_URL_PATH)


def _resource(name: str, path: str, params: dict[str, Any], *, paginated: bool = True) -> EndpointResource:
    return {
        "name": name,
        "endpoint": {
            "path": path,
            "params": params,
            "data_selector": "data",
            "paginator": _paginator() if paginated else SinglePagePaginator(),
        },
    }


@frozen
class _ParentSpec:
    """A resource fetched only to resolve gids for the endpoints that fan out over it."""

    name: str
    # Placeholder the child's path carries, bound from this parent's gid per request.
    param: str
    path: str
    # How this parent is itself reached, so a chain can be built from the deepest level up.
    fan_out: FanOut = "none"
    opt_fields: list[str] = dataclasses.field(default_factory=list)
    organizations_only: bool = False
    # Emit each parent row once per `is_archived` value, so the child binds `{is_archived}` too.
    archived_states: bool = False


_PARENTS: dict[FanOut, _ParentSpec] = {
    # `is_organization` is opted in so the organization-only fan-out can drop plain workspaces.
    "workspace": _ParentSpec(
        name="workspaces", param="workspace_gid", path="/workspaces", opt_fields=["is_organization"]
    ),
    "organization": _ParentSpec(
        name="workspaces",
        param="workspace_gid",
        path="/workspaces",
        opt_fields=["is_organization"],
        organizations_only=True,
    ),
    "project": _ParentSpec(
        name="projects", param="project_gid", path="/projects?workspace={workspace_gid}", fan_out="workspace"
    ),
    "task": _ParentSpec(name="tasks", param="task_gid", path="/tasks?project={project_gid}", fan_out="project"),
    "goal": _ParentSpec(name="goals", param="goal_gid", path="/goals?workspace={workspace_gid}", fan_out="workspace"),
    # Scoped per workspace because Asana rejects an unscoped /users for a multi-workspace token.
    "user": _ParentSpec(name="users", param="user_gid", path="/users?workspace={workspace_gid}", fan_out="workspace"),
    "team": _ParentSpec(
        name="teams", param="team_gid", path="/organizations/{workspace_gid}/teams", fan_out="organization"
    ),
    "portfolio": _ParentSpec(
        name="portfolios",
        param="portfolio_gid",
        path="/portfolios?workspace={workspace_gid}&owner=me",
        fan_out="workspace",
    ),
    "workspace_archived_states": _ParentSpec(
        name="workspaces", param="workspace_gid", path="/workspaces", archived_states=True
    ),
}

ARCHIVED_PARAM = "is_archived"
ARCHIVED_STATES = ("false", "true")


def _resolve(spec: _ParentSpec) -> dict[str, Any]:
    return {"type": "resolve", "resource": spec.name, "field": "gid"}


def _parent_chain(fan_out: FanOut) -> list[str | EndpointResource]:
    """Every resource needed to produce the gids a `fan_out` endpoint binds, outermost first."""
    if fan_out == "none":
        return []

    spec = _PARENTS[fan_out]
    params: dict[str, Any] = {"limit": PAGE_SIZE}
    if spec.opt_fields:
        params["opt_fields"] = ",".join(spec.opt_fields)
    if spec.fan_out != "none":
        params[_PARENTS[spec.fan_out].param] = _resolve(_PARENTS[spec.fan_out])

    resource = _resource(spec.name, spec.path, params)
    if spec.organizations_only:
        # `/organizations/{gid}/...` is only valid for organization workspaces; returning [] drops
        # the row so the child fan-out never requests it.
        resource["data_map"] = lambda workspace: workspace if workspace.get("is_organization") else []
    if spec.archived_states:
        resource["data_map"] = lambda row: [{**row, ARCHIVED_PARAM: state} for state in ARCHIVED_STATES]

    return [*_parent_chain(spec.fan_out), resource]


def _build_resources(config: AsanaEndpointConfig) -> list[str | EndpointResource]:
    """Build the rest_source resource chain for an endpoint, fanning out over parents as needed.
    Only the last (target) resource's rows are surfaced; parents exist solely to resolve gids."""
    target_params: dict[str, Any] = {"limit": PAGE_SIZE} if config.paginated else {}
    if config.opt_fields:
        target_params["opt_fields"] = ",".join(config.opt_fields)

    if config.fan_out != "none":
        spec = _PARENTS[config.fan_out]
        target_params[spec.param] = _resolve(spec)
        if spec.archived_states:
            target_params[ARCHIVED_PARAM] = {"type": "resolve", "resource": spec.name, "field": ARCHIVED_PARAM}

    target = _resource(config.name, config.path, target_params, paginated=config.paginated)
    if config.parent_fields:
        target["include_from_parent"] = list(config.parent_fields)
        target["data_map"] = rename_parent_fields(_PARENTS[config.fan_out].name, config.parent_fields)

    return [*_parent_chain(config.fan_out), target]


def asana_source(
    access_token: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[AsanaResumeConfig],
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = ASANA_ENDPOINTS[endpoint]

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": ASANA_BASE_URL,
            # Auth (Bearer) is supplied via the framework auth config so the token is redacted from
            # logs; only the non-secret Accept header is set here.
            "headers": {"Accept": "application/json"},
            "auth": {"type": "bearer", "token": access_token},
            "paginator": _paginator(),
        },
        "resources": _build_resources(config),
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if (
            resume is not None
            and resume.paginator_state is not None
            and time.time() - resume.saved_at < PAGINATION_STATE_MAX_AGE_SECONDS
        ):
            initial_paginator_state = resume.paginator_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only while there's more to fetch; the framework saves AFTER a page is yielded so a
        # crash re-yields the last page (merge dedupes on gid) rather than skipping it. Multi-level
        # (project) fan-out disables resume entirely, so this is never called for those endpoints.
        if state:
            resumable_source_manager.save_state(AsanaResumeConfig(paginator_state=state, saved_at=time.time()))

    resources = rest_api_resources(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    target = next(resource for resource in resources if resource.name == endpoint)

    return SourceResponse(
        name=endpoint,
        items=lambda: target,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="week" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        column_hints=target.column_hints,
    )


def validate_credentials(access_token: str) -> bool:
    """Confirm the personal access token is valid. /users/me needs no extra scopes."""
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(access_token,)),
        f"{ASANA_BASE_URL}/users/me",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    return ok
