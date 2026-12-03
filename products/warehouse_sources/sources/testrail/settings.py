from dataclasses import dataclass, field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# Paginated bulk endpoints accept a `limit` of up to 250; the largest page minimises round trips.
PAGE_SIZE = 250

# Where the endpoint sits in TestRail's resource hierarchy, which drives fan-out:
# instance-level endpoints are a single listing, project/suite/run/case endpoints iterate parents.
TestrailScope = Literal["instance", "project", "suite", "run", "case"]


def _epoch_incremental_field(name: str) -> list[IncrementalField]:
    # TestRail timestamps (`created_on` / `updated_on`) are UNIX epoch integers, and its
    # `*_after` filters take the same epoch format, so the advertised cursor is an Integer.
    return [
        {
            "label": name,
            "type": IncrementalFieldType.Integer,
            "field": name,
            "field_type": IncrementalFieldType.Integer,
        },
    ]


@dataclass(frozen=False)
class TestrailEndpointConfig:
    name: str
    # API method segment, e.g. "get_cases" in index.php?/api/v2/get_cases/{project_id}.
    method: str
    scope: TestrailScope
    # Key of the record list inside the bulk pagination envelope
    # ({"offset": ..., "limit": ..., "size": ..., "_links": ..., "<key>": [...]}). Endpoints
    # documented as returning a plain JSON array still declare it so the transport tolerates
    # either shape.
    response_key: str
    # Whether the endpoint documents limit/offset pagination (TestRail 6.7+ bulk endpoints).
    paginated: bool
    # Server-side UNIX-timestamp filter param (e.g. "updated_after"); None = full refresh only.
    incremental_param: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # TestRail record IDs are instance-global (case C123 / run R45 identifiers are unique across
    # projects), so `id` is a safe table-wide primary key even for fan-out endpoints.
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Stable UNIX-timestamp field to bucket the Delta table on (datetime partitioning). Never the
    # incremental cursor when that is `updated_after` — a partition key must not move, so `cases`
    # partitions on `created_on` even though it syncs incrementally on `updated_on`. Only set for
    # endpoints whose records carry `created_on`; the rest stay unpartitioned.
    partition_key: Optional[str] = None
    # For project-scoped listings of instance-wide records (one record comes back for every
    # project it is enabled in), keep only the first row per `id`.
    dedupe_across_projects: bool = False


TESTRAIL_ENDPOINTS: dict[str, TestrailEndpointConfig] = {
    "projects": TestrailEndpointConfig(
        name="projects",
        method="get_projects",
        scope="instance",
        response_key="projects",
        # get_projects only filters by is_completed — no server-side timestamp, so full refresh.
        paginated=True,
    ),
    "users": TestrailEndpointConfig(
        name="users",
        method="get_users",
        scope="project",
        response_key="users",
        # Documented as a plain array; instance-wide listing needs an administrator account, so
        # the transport falls back to per-project listing (see _users_rows).
        paginated=False,
    ),
    "suites": TestrailEndpointConfig(
        name="suites",
        method="get_suites",
        scope="project",
        response_key="suites",
        paginated=False,
    ),
    "sections": TestrailEndpointConfig(
        name="sections",
        method="get_sections",
        scope="suite",
        response_key="sections",
        # get_sections exposes no timestamp filter, so full refresh only.
        paginated=True,
    ),
    "cases": TestrailEndpointConfig(
        name="cases",
        method="get_cases",
        scope="suite",
        response_key="cases",
        paginated=True,
        # get_cases filters server-side on updated_after (UNIX timestamp against updated_on).
        incremental_param="updated_after",
        incremental_fields=_epoch_incremental_field("updated_on"),
        partition_key="created_on",
    ),
    "milestones": TestrailEndpointConfig(
        name="milestones",
        method="get_milestones",
        scope="project",
        response_key="milestones",
        # Only is_completed / is_started filters are documented — no timestamp, full refresh.
        paginated=True,
    ),
    "runs": TestrailEndpointConfig(
        name="runs",
        method="get_runs",
        scope="project",
        response_key="runs",
        paginated=True,
        # get_runs / get_plans filter on created_after only (runs have no updated_after filter),
        # so incremental catches new runs but not later edits — completion state on already
        # synced rows only refreshes on a full refresh. Plan-entry runs ride the plan's
        # created_after, so runs added to a pre-watermark plan are also full-refresh-only
        # (see _runs_rows).
        incremental_param="created_after",
        incremental_fields=_epoch_incremental_field("created_on"),
        partition_key="created_on",
    ),
    "plans": TestrailEndpointConfig(
        name="plans",
        method="get_plans",
        scope="project",
        response_key="plans",
        paginated=True,
        incremental_param="created_after",
        incremental_fields=_epoch_incremental_field("created_on"),
        partition_key="created_on",
    ),
    "tests": TestrailEndpointConfig(
        name="tests",
        method="get_tests",
        scope="run",
        response_key="tests",
        # get_tests only filters by status_id and tests carry no timestamps, so full refresh.
        paginated=True,
    ),
    "results": TestrailEndpointConfig(
        name="results",
        method="get_results_for_run",
        scope="run",
        response_key="results",
        paginated=True,
        # get_results_for_run documents a created_after filter; results are append-only in
        # TestRail, so a created_on cursor is a genuine incremental sync.
        incremental_param="created_after",
        incremental_fields=_epoch_incremental_field("created_on"),
        partition_key="created_on",
    ),
    "statuses": TestrailEndpointConfig(
        name="statuses",
        method="get_statuses",
        scope="instance",
        response_key="statuses",
        paginated=False,
    ),
    "priorities": TestrailEndpointConfig(
        name="priorities",
        method="get_priorities",
        scope="instance",
        response_key="priorities",
        paginated=False,
    ),
    "case_types": TestrailEndpointConfig(
        name="case_types",
        method="get_case_types",
        scope="instance",
        response_key="case_types",
        paginated=False,
    ),
    "case_fields": TestrailEndpointConfig(
        name="case_fields",
        method="get_case_fields",
        scope="instance",
        response_key="case_fields",
        paginated=False,
    ),
    "result_fields": TestrailEndpointConfig(
        name="result_fields",
        method="get_result_fields",
        scope="instance",
        response_key="result_fields",
        paginated=False,
    ),
    "templates": TestrailEndpointConfig(
        name="templates",
        method="get_templates",
        scope="project",
        response_key="templates",
        paginated=False,
        # Templates are defined instance-wide and enabled per project.
        dedupe_across_projects=True,
    ),
    "configs": TestrailEndpointConfig(
        name="configs",
        method="get_configs",
        scope="project",
        response_key="configs",
        # One row per configuration group (a group belongs to one project), with its
        # configurations nested under `configs`.
        paginated=False,
    ),
    "case_statuses": TestrailEndpointConfig(
        name="case_statuses",
        method="get_case_statuses",
        scope="instance",
        response_key="case_statuses",
        # Requires TestRail Enterprise 7.3+; documented both as a plain array and as an envelope.
        paginated=False,
        primary_keys=["case_status_id"],
    ),
    "labels": TestrailEndpointConfig(
        name="labels",
        method="get_labels",
        scope="project",
        response_key="labels",
        # Only limit/offset are documented, so full refresh.
        paginated=True,
    ),
    "shared_steps": TestrailEndpointConfig(
        name="shared_steps",
        method="get_shared_steps",
        scope="project",
        response_key="shared_steps",
        paginated=True,
        incremental_param="updated_after",
        incremental_fields=_epoch_incremental_field("updated_on"),
        partition_key="created_on",
    ),
    "case_history": TestrailEndpointConfig(
        name="case_history",
        method="get_history_for_case",
        scope="case",
        response_key="history",
        paginated=True,
        # get_history_for_case has no timestamp filter, so the filter goes on the parent walk:
        # every change after the watermark bumps its case's updated_on, so get_cases with
        # updated_after finds every case with new history (see _case_history_rows).
        incremental_param="updated_after",
        incremental_fields=_epoch_incremental_field("created_on"),
        # Change ids are only documented per case, so the case id is part of the key.
        primary_keys=["case_id", "id"],
        partition_key="created_on",
    ),
}

ENDPOINTS = tuple(TESTRAIL_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in TESTRAIL_ENDPOINTS.items()
}
