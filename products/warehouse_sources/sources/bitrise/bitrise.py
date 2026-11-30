import dataclasses
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional
from urllib.parse import urlencode

import requests

from products.warehouse_sources.sources.bitrise.settings import BITRISE_ENDPOINTS
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    EndpointResource,
    JSONResponseCursorPaginator,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    make_tracked_session,
    rename_parent_fields,
    rest_api_resource,
    rest_api_resources,
)

BITRISE_BASE_URL = "https://api.bitrise.io/v0.1"
# Bitrise list endpoints cap `limit` at 50.
PAGE_LIMIT = 50
# The archived builds endpoint takes no paging anchor and returns at most 1000 builds per app.
ARCHIVED_BUILDS_LIMIT = 1000
# Safety overlap subtracted from the incremental watermark: builds that were still running (or on
# hold) at the last sync keep mutating (status, finished_at) after their trigger time, so each run
# re-pulls a trailing window and merge dedupes the re-fetched rows on the primary key.
INCREMENTAL_LOOKBACK = timedelta(hours=24)


@dataclasses.dataclass(frozen=False)
class BitriseResumeConfig:
    # Fan-out bookmark: retained only so pre-migration saved state still parses via
    # `dataclass(**saved)`. New runs never populate it; fan-out resume now lives in `fanout_state`.
    app_slug: str | None = None
    # `next` paging anchor for the flat apps and activities listings. None means "start at the
    # first page".
    next: str | None = None
    # Framework fan-out resume snapshot ({"completed": [...], "current": ..., "child_state": ...})
    # for the single-hop parent-app -> child-endpoint dependent resources (builds, pipelines,
    # workflows, branches, archived builds, build requests).
    fanout_state: dict[str, Any] | None = None


def _get_session(api_token: str) -> requests.Session:
    # Bitrise expects the raw token in the Authorization header (no Bearer prefix).
    return make_tracked_session(headers={"Authorization": api_token}, redact_values=(api_token,))


def _to_unix_timestamp(value: Any) -> int | None:
    """Convert an incremental cursor to the Unix timestamp Bitrise's `after` filter expects."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return int(dt.timestamp())
    if isinstance(value, date):
        return int(datetime.combine(value, datetime.min.time(), tzinfo=UTC).timestamp())
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None
    return None


def _build_after_param(should_use_incremental_field: bool, db_incremental_field_last_value: Any) -> int | None:
    if not should_use_incremental_field or db_incremental_field_last_value is None:
        return None
    timestamp = _to_unix_timestamp(db_incremental_field_last_value)
    if timestamp is None:
        return None
    return max(0, timestamp - int(INCREMENTAL_LOOKBACK.total_seconds()))


def _build_after_rfc3339_param(should_use_incremental_field: bool, db_incremental_field_last_value: Any) -> str | None:
    """The pipelines endpoint takes `after` as RFC3339, not the Unix timestamp builds expects."""
    timestamp = _build_after_param(should_use_incremental_field, db_incremental_field_last_value)
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_credentials(api_token: str) -> bool:
    """Confirm the token is genuine with a cheap probe.

    Personal access tokens can call /me; workspace API tokens are workspace-scoped and may not,
    so fall back to a one-app listing before declaring the token invalid.
    """
    session = _get_session(api_token)
    try:
        response = session.get(f"{BITRISE_BASE_URL}/me", timeout=10)
        if response.status_code == 200:
            return True
        response = session.get(f"{BITRISE_BASE_URL}/apps?{urlencode({'limit': 1})}", timeout=10)
        return response.status_code == 200
    except Exception:
        return False


def _client_config(api_token: str) -> ClientConfig:
    # Framework auth carries the raw token on the Authorization header (api_key, header, no prefix)
    # and redacts its value out of any raised error message and captured sample.
    return {
        "base_url": BITRISE_BASE_URL,
        "auth": {"type": "api_key", "api_key": api_token, "name": "Authorization", "location": "header"},
    }


def _cursor_paginator(cursor_param: str = "next") -> JSONResponseCursorPaginator:
    # Bitrise signals more pages with a `paging.next` anchor; absent on the final page. Most
    # endpoints take the anchor back as `?next=`, but the pipelines endpoints renamed that param to
    # `before` and deprecated `next`.
    return JSONResponseCursorPaginator(cursor_path="paging.next", cursor_param=cursor_param)


def _apps_resource() -> EndpointResource:
    return {
        "name": "apps",
        "endpoint": {
            "path": "/apps",
            "params": {"limit": PAGE_LIMIT},
            "data_selector": "data",
            "paginator": _cursor_paginator(),
        },
    }


def _activities_resource() -> EndpointResource:
    return {
        "name": "activities",
        "endpoint": {
            "path": "/me/activities",
            "params": {"limit": PAGE_LIMIT},
            "data_selector": "data",
            "paginator": _cursor_paginator(),
        },
    }


def _organizations_resource() -> EndpointResource:
    # The organizations listing takes no params and returns every org in one body.
    return {
        "name": "organizations",
        "endpoint": {
            "path": "/organizations",
            "data_selector": "data",
            "paginator": SinglePagePaginator(),
        },
    }


def _builds_child_params(after: int | None) -> dict[str, Any]:
    params: dict[str, Any] = {
        "app_slug": {"type": "resolve", "resource": "apps", "field": "slug"},
        "limit": PAGE_LIMIT,
        "sort_by": "created_at",
    }
    if after is not None:
        params["after"] = after
    return params


def _flat_cursor_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    resource: EndpointResource,
) -> Resource:
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_token),
        "resources": [resource],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.next:
            initial_paginator_state = {"cursor": resume.next}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only when a next page remains; save AFTER a page is yielded so a crash re-yields
        # the last page (merge dedupes) rather than skipping it.
        if state and state.get("cursor"):
            resumable_source_manager.save_state(BitriseResumeConfig(next=state["cursor"]))

    return rest_api_resource(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )


def _single_hop_fanout_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    child_resource: EndpointResource,
) -> Resource:
    """Drive an apps -> child single-hop fan-out with framework resume.

    The parent app list is re-fetched each run; already-completed apps are skipped and the app in
    progress resumes from its saved page anchor. A stale bookmark (app deleted between runs) simply
    isn't in the re-fetched list, so the fan-out restarts from the remaining apps and merge dedupes.
    """
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_token),
        "resources": [_apps_resource(), child_resource],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        # Only a framework-shaped fan-out snapshot can be resumed; a pre-migration app bookmark can't
        # be reconstructed here, so restart the fan-out.
        if resume is not None and resume.fanout_state:
            initial_paginator_state = resume.fanout_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if state is not None:
            resumable_source_manager.save_state(BitriseResumeConfig(fanout_state=state))

    resources = rest_api_resources(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )
    child_name = child_resource["name"]
    return next(resource for resource in resources if getattr(resource, "name", None) == child_name)


def _builds_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    after: int | None,
) -> Resource:
    child_resource: EndpointResource = {
        "name": "builds",
        # Inject the parent app slug into each build row under its historical `app_slug` column.
        "include_from_parent": ["slug"],
        "endpoint": {
            "path": "/apps/{app_slug}/builds",
            "params": _builds_child_params(after),
            "data_selector": "data",
            "paginator": _cursor_paginator(),
            # An app deleted between enumeration and this fetch 404s; treat it as an empty page and
            # stop this app rather than failing the whole sync.
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": rename_parent_fields("apps", {"slug": "app_slug"}),
    }
    return _single_hop_fanout_source(api_token, team_id, job_id, resumable_source_manager, child_resource)


def _pipelines_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    after: str | None,
) -> Resource:
    params: dict[str, Any] = {
        "app_slug": {"type": "resolve", "resource": "apps", "field": "slug"},
        "limit": PAGE_LIMIT,
    }
    if after is not None:
        params["after"] = after

    child_resource: EndpointResource = {
        "name": "pipelines",
        "include_from_parent": ["slug"],
        "endpoint": {
            "path": "/apps/{app_slug}/pipelines",
            "params": params,
            "data_selector": "data",
            # The anchor comes back as `paging.next` but is sent as `?before=`; `?next=` is the
            # deprecated spelling of the same param.
            "paginator": _cursor_paginator(cursor_param="before"),
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": rename_parent_fields("apps", {"slug": "app_slug"}),
    }
    return _single_hop_fanout_source(api_token, team_id, job_id, resumable_source_manager, child_resource)


def _explode_app_name_list(column: str) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
    """Explode a `{"data": ["a", "b"]}` body into one row per bare name, keyed on the parent app."""

    def _explode(row: dict[str, Any]) -> list[dict[str, Any]]:
        app_slug = row.get("_apps_slug")
        return [{"app_slug": app_slug, column: name} for name in row.get("data") or []]

    return _explode


def _app_name_list_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    name: str,
    path: str,
    column: str,
) -> Resource:
    child_resource: EndpointResource = {
        "name": name,
        "include_from_parent": ["slug"],
        "endpoint": {
            "path": path,
            "params": {"app_slug": {"type": "resolve", "resource": "apps", "field": "slug"}},
            # No data_selector: the whole `{"data": [...]}` body is yielded as one row, then the
            # data_map explodes it into one row per bare name.
            "paginator": SinglePagePaginator(),
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": _explode_app_name_list(column),
    }
    return _single_hop_fanout_source(api_token, team_id, job_id, resumable_source_manager, child_resource)


def _single_page_app_child_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    name: str,
    path: str,
    extra_params: dict[str, Any],
    data_selector: str = "data",
) -> Resource:
    params: dict[str, Any] = {"app_slug": {"type": "resolve", "resource": "apps", "field": "slug"}, **extra_params}
    child_resource: EndpointResource = {
        "name": name,
        "include_from_parent": ["slug"],
        "endpoint": {
            "path": path,
            "params": params,
            "data_selector": data_selector,
            "paginator": SinglePagePaginator(),
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": rename_parent_fields("apps", {"slug": "app_slug"}),
    }
    return _single_hop_fanout_source(api_token, team_id, job_id, resumable_source_manager, child_resource)


def _explode_available_stacks(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Explode the `{"<stack id>": {...}}` map into one row per stack, keeping the map key as `id`."""
    return [{**stack, "id": stack.get("id") or stack_id} for stack_id, stack in row.items() if isinstance(stack, dict)]


def _available_stacks_source(
    api_token: str,
    team_id: int,
    job_id: str,
) -> Resource:
    resource: EndpointResource = {
        "name": "available_stacks",
        "endpoint": {
            "path": "/available-stacks",
            # The body is a bare map keyed by stack id, so take it whole and let data_map explode it.
            "data_selector": "$",
            "paginator": SinglePagePaginator(),
        },
        "data_map": _explode_available_stacks,
    }
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_token),
        "resources": [resource],
    }
    return rest_api_resource(rest_config, team_id, job_id, None)


def _organizations_source(
    api_token: str,
    team_id: int,
    job_id: str,
) -> Resource:
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_token),
        "resources": [_organizations_resource()],
    }
    return rest_api_resource(rest_config, team_id, job_id, None)


def _organization_child_source(
    api_token: str,
    team_id: int,
    job_id: str,
    name: str,
    path: str,
) -> Resource:
    """Fan out over organizations without resume.

    An account belongs to a handful of organizations and each per-organization listing is one page,
    so a retry re-fetches the whole table cheaply and merge dedupes it.
    """
    child_resource: EndpointResource = {
        "name": name,
        "include_from_parent": ["slug"],
        "endpoint": {
            "path": path,
            "params": {"org_slug": {"type": "resolve", "resource": "organizations", "field": "slug"}},
            # The members and groups listings return a bare JSON array, not a `{"data": [...]}` envelope.
            "data_selector": "$",
            "paginator": SinglePagePaginator(),
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": rename_parent_fields("organizations", {"slug": "org_slug"}),
    }
    rest_config: RESTAPIConfig = {
        "client": _client_config(api_token),
        "resources": [_organizations_resource(), child_resource],
    }
    resources = rest_api_resources(rest_config, team_id, job_id, None)
    return next(resource for resource in resources if getattr(resource, "name", None) == name)


def _workflows_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
) -> Resource:
    return _app_name_list_source(
        api_token,
        team_id,
        job_id,
        resumable_source_manager,
        name="workflows",
        path="/apps/{app_slug}/build-workflows",
        column="workflow",
    )


def _branches_source(
    api_token: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
) -> Resource:
    return _app_name_list_source(
        api_token,
        team_id,
        job_id,
        resumable_source_manager,
        name="branches",
        path="/apps/{app_slug}/branches",
        column="branch",
    )


def _build_child_source(
    api_token: str,
    team_id: int,
    job_id: str,
    after: int | None,
    child_resource: EndpointResource,
    finished_builds_only: bool = False,
) -> Resource:
    """Two-level fan-out: apps -> builds -> one listing per build.

    The incremental filter applies at the parent builds level (`after` on trigger time), and each
    child row carries `build_triggered_at` (plus `app_slug`/`build_slug`) so the pipeline can
    watermark on it. With two dependent resources the framework disables resume; retries re-fetch and
    merge dedupes on the primary key.
    """
    rename_app_slug = rename_parent_fields("apps", {"slug": "app_slug"})

    def _builds_map(row: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        # Status 0 is a build that has not finished yet; dropping it here means no child request is
        # made for it.
        if finished_builds_only and row.get("status") == 0:
            return []
        return rename_app_slug(row)

    builds_resource: EndpointResource = {
        "name": "builds",
        "include_from_parent": ["slug"],
        "endpoint": {
            "path": "/apps/{app_slug}/builds",
            "params": _builds_child_params(after),
            "data_selector": "data",
            "paginator": _cursor_paginator(),
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": _builds_map,
    }

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_token),
        "resources": [_apps_resource(), builds_resource, child_resource],
    }
    resources = rest_api_resources(rest_config, team_id, job_id, None)
    child_name = child_resource["name"]
    return next(resource for resource in resources if getattr(resource, "name", None) == child_name)


def _build_child_params() -> dict[str, Any]:
    return {
        "app_slug": {"type": "resolve", "resource": "builds", "field": "app_slug"},
        "build_slug": {"type": "resolve", "resource": "builds", "field": "slug"},
    }


def _artifacts_source(
    api_token: str,
    team_id: int,
    job_id: str,
    after: int | None,
) -> Resource:
    artifacts_resource: EndpointResource = {
        "name": "artifacts",
        "include_from_parent": ["app_slug", "slug", "triggered_at"],
        "endpoint": {
            "path": "/apps/{app_slug}/builds/{build_slug}/artifacts",
            "params": {**_build_child_params(), "limit": PAGE_LIMIT},
            "data_selector": "data",
            "paginator": _cursor_paginator(),
            "response_actions": [{"status_code": 404, "action": "ignore"}],
        },
        "data_map": rename_parent_fields(
            "builds", {"app_slug": "app_slug", "slug": "build_slug", "triggered_at": "build_triggered_at"}
        ),
    }
    return _build_child_source(api_token, team_id, job_id, after, artifacts_resource)


def _explode_build_test_results(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Explode the nested `test_suites` tree into one row per test case, numbered in report order."""
    parent = {
        "app_slug": row.get("_builds_app_slug"),
        "build_slug": row.get("_builds_slug"),
        "build_triggered_at": row.get("_builds_triggered_at"),
    }
    rows: list[dict[str, Any]] = []

    def _walk(suites: Any, path: list[Any]) -> None:
        for suite in suites or []:
            if not isinstance(suite, dict):
                continue
            suite_path = [*path, suite.get("name")]
            for case in suite.get("test_cases") or []:
                if isinstance(case, dict):
                    rows.append({**case, **parent, "test_suite_path": suite_path, "test_case_index": len(rows)})
            _walk(suite.get("test_suites"), suite_path)

    _walk(row.get("test_suites"), [])
    return rows


def _build_test_results_source(
    api_token: str,
    team_id: int,
    job_id: str,
    after: int | None,
) -> Resource:
    test_results_resource: EndpointResource = {
        "name": "build_test_results",
        "include_from_parent": ["app_slug", "slug", "triggered_at"],
        "endpoint": {
            "path": "/apps/{app_slug}/builds/{build_slug}/test-results",
            # An explicit sort keeps the order of the test cases, and so their index, stable between reads.
            "params": {**_build_child_params(), "sort_by": "name"},
            # The body is one `{"test_suites": [...]}` object; data_map explodes it into test cases.
            "data_selector": "$",
            # The endpoint has no paging params, and `limit` is only an optional cap, so one
            # unlimited request returns every test case of the build.
            "paginator": SinglePagePaginator(),
            # Bitrise answers 403 only when the app's workspace plan has no test reports. A token can
            # see apps of several workspaces, so skip that app rather than fail the whole table.
            "response_actions": [
                {"status_code": 403, "action": "ignore"},
                {"status_code": 404, "action": "ignore"},
            ],
        },
        "data_map": _explode_build_test_results,
    }
    # Bitrise answers 400 for a build that has not finished yet, so those builds are not requested.
    # A later sync reads them through the incremental lookback window.
    return _build_child_source(api_token, team_id, job_id, after, test_results_resource, finished_builds_only=True)


def bitrise_source(
    api_token: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BitriseResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    after = _build_after_param(should_use_incremental_field, db_incremental_field_last_value)

    if endpoint == "apps":
        resource = _flat_cursor_source(api_token, team_id, job_id, resumable_source_manager, _apps_resource())
    elif endpoint == "builds":
        resource = _builds_source(api_token, team_id, job_id, resumable_source_manager, after)
    elif endpoint == "pipelines":
        resource = _pipelines_source(
            api_token,
            team_id,
            job_id,
            resumable_source_manager,
            _build_after_rfc3339_param(should_use_incremental_field, db_incremental_field_last_value),
        )
    elif endpoint == "workflows":
        resource = _workflows_source(api_token, team_id, job_id, resumable_source_manager)
    elif endpoint == "branches":
        resource = _branches_source(api_token, team_id, job_id, resumable_source_manager)
    elif endpoint == "organizations":
        resource = _organizations_source(api_token, team_id, job_id)
    elif endpoint == "organization_members":
        resource = _organization_child_source(
            api_token, team_id, job_id, name="organization_members", path="/organizations/{org_slug}/members"
        )
    elif endpoint == "organization_groups":
        resource = _organization_child_source(
            api_token, team_id, job_id, name="organization_groups", path="/organizations/{org_slug}/groups"
        )
    elif endpoint == "artifacts":
        resource = _artifacts_source(api_token, team_id, job_id, after)
    elif endpoint == "archived_builds":
        resource = _single_page_app_child_source(
            api_token,
            team_id,
            job_id,
            resumable_source_manager,
            name="archived_builds",
            path="/apps/{app_slug}/archived-builds",
            extra_params={"limit": ARCHIVED_BUILDS_LIMIT},
        )
    elif endpoint == "build_requests":
        resource = _single_page_app_child_source(
            api_token,
            team_id,
            job_id,
            resumable_source_manager,
            name="build_requests",
            path="/apps/{app_slug}/build-requests",
            extra_params={},
        )
    elif endpoint == "activities":
        resource = _flat_cursor_source(api_token, team_id, job_id, resumable_source_manager, _activities_resource())
    elif endpoint == "available_stacks":
        resource = _available_stacks_source(api_token, team_id, job_id)
    elif endpoint == "quarantined_tests":
        resource = _single_page_app_child_source(
            api_token,
            team_id,
            job_id,
            resumable_source_manager,
            name="quarantined_tests",
            path="/apps/{app_slug}/quarantined-tests",
            extra_params={},
            data_selector="quarantined_tests",
        )
    elif endpoint == "build_test_results":
        resource = _build_test_results_source(api_token, team_id, job_id, after)
    elif endpoint == "test_devices":
        resource = _single_page_app_child_source(
            api_token,
            team_id,
            job_id,
            resumable_source_manager,
            name="test_devices",
            path="/apps/{app_slug}/test-devices",
            extra_params={},
        )
    else:
        raise ValueError(f"Unknown Bitrise endpoint: {endpoint}")

    endpoint_config = BITRISE_ENDPOINTS[endpoint]
    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=endpoint_config.primary_keys,
        # Bitrise returns builds and pipelines newest-first and the fan-out walks app by app, so
        # rows never arrive in ascending timestamp order. desc mode persists the incremental
        # watermark only at successful job end, which is the only safe point for a fan-out stream.
        sort_mode="desc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if endpoint_config.partition_key else None,
        partition_format="week" if endpoint_config.partition_key else None,
        partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
    )
