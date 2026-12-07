from collections.abc import Callable, Iterable
from typing import Any, cast

from products.warehouse_sources.sources.coda.settings import CODA_ENDPOINTS
from products.warehouse_sources.sources.sdk import (
    EndpointResource,
    JSONResponseCursorPaginator,
    ResponseAction,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    frozen,
    make_tracked_session,
    rest_api_resources,
    validate_via_probe,
)

CODA_BASE_URL = "https://coda.io/apis/v1"
PAGE_SIZE = 100
ROWS_PAGE_SIZE = 200
PAGE_CONTENT_PAGE_SIZE = 500


@frozen
class CodaResumeConfig:
    # What the framework handed the resume hook: the next page token of a list endpoint, or the
    # finished and in-progress parents of a fan-out. Stored unchanged.
    paginator_state: dict[str, Any] | None = None
    # The last page of a list endpoint is handed on, so a resume reads nothing again.
    completed: bool = False


# The docs list also returns docs the token user only opened (shared or published docs from other
# workspaces). Their sharing settings and their workspace's members are not readable, so skip those
# parents instead of failing the whole fan-out.
_SKIP_INACCESSIBLE_PARENT: list[ResponseAction] = [
    {"status_code": 403, "action": "ignore"},
    {"status_code": 404, "action": "ignore"},
]


def _cursor_paginator() -> JSONResponseCursorPaginator:
    # Coda hands back an opaque `nextPageToken` in the body and expects it echoed as `pageToken`;
    # a page without a token ends the stream, so an empty intermediate page (token present) keeps going.
    return JSONResponseCursorPaginator(cursor_path="nextPageToken", cursor_param="pageToken")


def _map_row(
    renames: dict[str, str] | None = None,
    lift_ids: dict[str, str] | None = None,
    lift_fields: dict[tuple[str, str], str] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    # `renames`: include_from_parent carries fields as `_<parent>_<field>`; rename them back to the
    # flat `_doc_id` / `_table_id` keys the composite primary keys and downstream schema expect.
    # `lift_ids`: analytics items nest their subject under `doc` / `page`; lift that object's id to a
    # top-level column so it can serve as a merge primary key. `lift_fields` does the same for any
    # nested field, keyed by (nested object, field).
    def _mapper(row: dict[str, Any]) -> dict[str, Any]:
        for src, dst in (renames or {}).items():
            if src in row:
                row[dst] = row.pop(src)
        for nested_key, dst in (lift_ids or {}).items():
            nested = row.get(nested_key)
            if isinstance(nested, dict) and "id" in nested:
                row[dst] = nested["id"]
        for (nested_key, nested_field), dst in (lift_fields or {}).items():
            nested = row.get(nested_key)
            if isinstance(nested, dict) and nested_field in nested:
                row[dst] = nested[nested_field]
        return row

    return _mapper


def _docs_resource() -> EndpointResource:
    return {
        "name": "docs",
        "endpoint": {
            "path": "/docs",
            "params": {"limit": PAGE_SIZE},
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
    }


def _tables_resource() -> EndpointResource:
    return {
        "name": "tables",
        "endpoint": {
            "path": "/docs/{doc_id}/tables",
            "params": {
                "doc_id": {"type": "resolve", "resource": "docs", "field": "id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        # Carry the parent doc id into every table row so ids that are only unique within a doc
        # get a composite primary key.
        "include_from_parent": ["id"],
        "data_map": _map_row(renames={"_docs_id": "_doc_id"}),
    }


def _rows_resource() -> EndpointResource:
    return {
        "name": "rows",
        "endpoint": {
            "path": "/docs/{doc_id}/tables/{table_id}/rows",
            "params": {
                # Both path params bind fields of the same parent table row (doc_id is carried in
                # from the tables resource via include_from_parent above).
                "doc_id": {"type": "resolve", "resource": "tables", "field": "_doc_id"},
                "table_id": {"type": "resolve", "resource": "tables", "field": "id"},
                "limit": ROWS_PAGE_SIZE,
                # Column names instead of opaque column ids in `values`.
                "useColumnNames": "true",
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        "include_from_parent": ["_doc_id", "id"],
        "data_map": _map_row(renames={"_tables__doc_id": "_doc_id", "_tables_id": "_table_id"}),
    }


def _columns_resource() -> EndpointResource:
    return {
        "name": "columns",
        "endpoint": {
            "path": "/docs/{doc_id}/tables/{table_id}/columns",
            "params": {
                # Both path params bind fields of the same parent table row (doc_id is carried in
                # from the tables resource via include_from_parent above).
                "doc_id": {"type": "resolve", "resource": "tables", "field": "_doc_id"},
                "table_id": {"type": "resolve", "resource": "tables", "field": "id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        "include_from_parent": ["_doc_id", "id"],
        "data_map": _map_row(renames={"_tables__doc_id": "_doc_id", "_tables_id": "_table_id"}),
    }


def _doc_analytics_resource() -> EndpointResource:
    return {
        "name": "doc_analytics",
        "endpoint": {
            "path": "/analytics/docs",
            "params": {"limit": PAGE_SIZE},
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        # Each item nests the doc under `doc`; lift its id so it can key the merge.
        "data_map": _map_row(lift_ids={"doc": "doc_id"}),
    }


def _page_analytics_resource() -> EndpointResource:
    return {
        "name": "page_analytics",
        "endpoint": {
            "path": "/analytics/docs/{doc_id}/pages",
            "params": {
                "doc_id": {"type": "resolve", "resource": "docs", "field": "id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        # Carry the parent doc id, and lift the nested page id, so each row has a composite key.
        "include_from_parent": ["id"],
        "data_map": _map_row(renames={"_docs_id": "_doc_id"}, lift_ids={"page": "page_id"}),
    }


def _pack_analytics_resource() -> EndpointResource:
    return {
        "name": "pack_analytics",
        "endpoint": {
            "path": "/analytics/packs",
            "params": {"limit": PAGE_SIZE},
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        # Each item nests the pack under `pack`; lift its id so it can key the merge.
        "data_map": _map_row(lift_ids={"pack": "pack_id"}),
    }


def _pack_formula_analytics_resource() -> EndpointResource:
    return {
        "name": "pack_formula_analytics",
        "endpoint": {
            "path": "/analytics/packs/{pack_id}/formulas",
            "params": {
                "pack_id": {"type": "resolve", "resource": "pack_analytics", "field": "pack_id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
            "response_actions": _SKIP_INACCESSIBLE_PARENT,
        },
        "include_from_parent": ["pack_id"],
        # Formulas have no id; their name and type, unique within a Pack, key the merge.
        "data_map": _map_row(
            renames={"_pack_analytics_pack_id": "_pack_id"},
            lift_fields={("formula", "name"): "formula_name", ("formula", "type"): "formula_type"},
        ),
    }


def _packs_resource() -> EndpointResource:
    return {
        "name": "packs",
        "endpoint": {
            "path": "/packs",
            "params": {"limit": PAGE_SIZE},
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
    }


def _pack_reviews_resource() -> EndpointResource:
    return {
        "name": "pack_reviews",
        "endpoint": {
            "path": "/packs/{pack_id}/reviews",
            "params": {
                "pack_id": {"type": "resolve", "resource": "packs", "field": "id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
            # The packs list includes public Packs the token cannot manage; their reviews are not readable.
            "response_actions": _SKIP_INACCESSIBLE_PARENT,
        },
    }


def _categories_resource() -> EndpointResource:
    return {
        "name": "categories",
        "endpoint": {
            "path": "/categories",
            "data_selector": "items",
            # The response has no page token: all categories come back in one response.
            "paginator": "single_page",
        },
    }


def _folders_resource() -> EndpointResource:
    return {
        "name": "folders",
        "endpoint": {
            "path": "/folders",
            "params": {"limit": PAGE_SIZE},
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
    }


def _doc_object_resource(name: str) -> EndpointResource:
    # Pages, controls and formulas are all listed per doc with the same shape.
    return {
        "name": name,
        "endpoint": {
            "path": f"/docs/{{doc_id}}/{name}",
            "params": {
                "doc_id": {"type": "resolve", "resource": "docs", "field": "id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        "include_from_parent": ["id"],
        "data_map": _map_row(renames={"_docs_id": "_doc_id"}),
    }


def _canvas_pages_resource() -> EndpointResource:
    # Only canvas pages have content elements; embed and sync pages are skipped as parents.
    resource = _doc_object_resource("pages")
    rename = _map_row(renames={"_docs_id": "_doc_id"})

    def _mapper(row: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        if row.get("contentType", "canvas") != "canvas":
            return []
        return rename(row)

    resource["data_map"] = _mapper
    return resource


def _page_content_resource() -> EndpointResource:
    return {
        "name": "page_content",
        "endpoint": {
            "path": "/docs/{doc_id}/pages/{page_id}/content",
            "params": {
                "doc_id": {"type": "resolve", "resource": "pages", "field": "_doc_id"},
                "page_id": {"type": "resolve", "resource": "pages", "field": "id"},
                "limit": PAGE_CONTENT_PAGE_SIZE,
                "contentFormat": "plainText",
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
            # A page deleted after the pages list was read returns 404 or 410.
            "response_actions": [*_SKIP_INACCESSIBLE_PARENT, {"status_code": 410, "action": "ignore"}],
        },
        "include_from_parent": ["_doc_id", "id"],
        "data_map": _map_row(renames={"_pages__doc_id": "_doc_id", "_pages_id": "_page_id"}),
    }


def _permissions_resource() -> EndpointResource:
    return {
        "name": "permissions",
        "endpoint": {
            "path": "/docs/{doc_id}/acl/permissions",
            "params": {
                "doc_id": {"type": "resolve", "resource": "docs", "field": "id"},
                "limit": PAGE_SIZE,
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
            "response_actions": _SKIP_INACCESSIBLE_PARENT,
        },
        "include_from_parent": ["id"],
        "data_map": _map_row(renames={"_docs_id": "_doc_id"}),
    }


def _first_doc_per_workspace() -> Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]:
    seen: set[str] = set()

    def _mapper(row: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        workspace_id = row.get("workspaceId")
        if workspace_id is None or workspace_id in seen:
            return []
        seen.add(workspace_id)
        return row

    return _mapper


def _workspaces_resource() -> EndpointResource:
    # Coda has no endpoint that lists workspaces, so walk the docs list and keep one doc per
    # workspace. The workspace endpoints then run once per workspace instead of once per doc.
    return {
        "name": "workspaces",
        "endpoint": {
            "path": "/docs",
            "params": {"limit": PAGE_SIZE},
            "data_selector": "items",
            "paginator": _cursor_paginator(),
        },
        "data_map": _first_doc_per_workspace(),
    }


def _workspace_users_resource() -> EndpointResource:
    return {
        "name": "workspace_users",
        "endpoint": {
            # This endpoint documents no `limit` parameter, only `pageToken`.
            "path": "/workspaces/{workspace_id}/users",
            "params": {
                "workspace_id": {"type": "resolve", "resource": "workspaces", "field": "workspaceId"},
            },
            "data_selector": "items",
            "paginator": _cursor_paginator(),
            # Only workspace admins can list members.
            "response_actions": _SKIP_INACCESSIBLE_PARENT,
        },
        "include_from_parent": ["workspaceId"],
        "data_map": _map_row(renames={"_workspaces_workspaceId": "_workspace_id"}),
    }


def _workspace_role_activity_resource() -> EndpointResource:
    return {
        "name": "workspace_role_activity",
        "endpoint": {
            "path": "/workspaces/{workspace_id}/roles",
            "params": {
                "workspace_id": {"type": "resolve", "resource": "workspaces", "field": "workspaceId"},
            },
            "data_selector": "items",
            # The response has no page token: all months come back in one response.
            "paginator": "single_page",
            "response_actions": _SKIP_INACCESSIBLE_PARENT,
        },
        "include_from_parent": ["workspaceId"],
        "data_map": _map_row(renames={"_workspaces_workspaceId": "_workspace_id"}),
    }


def _resource_chain(endpoint: str) -> list[EndpointResource]:
    # Rows and columns fan out docs → tables → …, page content docs → pages → …; pages, controls, formulas, permissions and page
    # analytics fan out over docs; pack reviews fan out over packs; workspace endpoints fan out over the distinct workspaces of the
    # docs. Each endpoint's chain is the resources up to and including it, so iterating the leaf
    # drives its parents lazily. Fresh dicts per call — config setup mutates.
    if endpoint == "docs":
        return [_docs_resource()]
    if endpoint == "tables":
        return [_docs_resource(), _tables_resource()]
    if endpoint == "rows":
        return [_docs_resource(), _tables_resource(), _rows_resource()]
    if endpoint == "columns":
        return [_docs_resource(), _tables_resource(), _columns_resource()]
    if endpoint == "doc_analytics":
        return [_doc_analytics_resource()]
    if endpoint == "page_analytics":
        return [_docs_resource(), _page_analytics_resource()]
    if endpoint == "pack_analytics":
        return [_pack_analytics_resource()]
    if endpoint == "pack_formula_analytics":
        return [_pack_analytics_resource(), _pack_formula_analytics_resource()]
    if endpoint == "packs":
        return [_packs_resource()]
    if endpoint == "pack_reviews":
        return [_packs_resource(), _pack_reviews_resource()]
    if endpoint == "categories":
        return [_categories_resource()]
    if endpoint == "folders":
        return [_folders_resource()]
    if endpoint in ("pages", "controls", "formulas"):
        return [_docs_resource(), _doc_object_resource(endpoint)]
    if endpoint == "page_content":
        return [_docs_resource(), _canvas_pages_resource(), _page_content_resource()]
    if endpoint == "permissions":
        return [_docs_resource(), _permissions_resource()]
    if endpoint == "workspace_users":
        return [_workspaces_resource(), _workspace_users_resource()]
    if endpoint == "workspace_role_activity":
        return [_workspaces_resource(), _workspace_role_activity_resource()]
    raise ValueError(f"Unknown Coda endpoint: {endpoint!r}")


def coda_source(
    api_token: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[CodaResumeConfig],
) -> SourceResponse:
    resource_chain = _resource_chain(endpoint)
    config = CODA_ENDPOINTS[endpoint]

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": CODA_BASE_URL,
            "auth": {"type": "bearer", "token": api_token},
        },
        "resource_defaults": {},
        "resources": cast("list[str | EndpointResource]", resource_chain),
    }

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        if state:
            resumable_source_manager.save_state(CodaResumeConfig(paginator_state=state))
        elif state is None:
            resumable_source_manager.save_state(CodaResumeConfig(completed=True))

    # The framework resumes a fan-out with one dependent level only. Rows, columns and page content
    # chain two levels, so they read every doc and table or page again after a resume.
    resources = rest_api_resources(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=resume.paginator_state if resume is not None else None,
    )
    resource = next(r for r in resources if r.name == endpoint)
    completed = resume is not None and resume.completed

    def items() -> Iterable[Any]:
        return [] if completed else resource

    return SourceResponse(
        name=endpoint,
        on_complete=resumable_source_manager.clear_state,
        items=items,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        sort_mode="asc",
    )


def validate_credentials(api_token: str) -> bool:
    """Confirm the API token is valid with the whoami endpoint."""
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_token,)),
        f"{CODA_BASE_URL}/whoami",
        headers={"Authorization": f"Bearer {api_token}"},
    )
    return ok
