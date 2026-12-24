from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any, Optional

from products.warehouse_sources.sources.bloomerang.settings import (
    BLOOMERANG_ENDPOINTS,
    PAGE_SIZE,
    BloomerangEndpointConfig,
    BloomerangFanoutConfig,
)
from products.warehouse_sources.sources.sdk import (
    APIKeyAuth,
    ClientConfig,
    OffsetPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SourceResponse,
    create_response_hooks,
    frozen,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

BASE_URL = "https://api.bloomerang.co/v2"


@frozen
class BloomerangResumeConfig:
    # Next `skip` value to resume from. Matches OffsetPaginator's own resume-state shape. For a
    # fan-out table it is the `skip` of the parent page.
    next_offset: int
    # Fan-out tables only: the first parent on that parent page that is not fully read.
    parent_index: int = 0
    # Tables with `param_variants` only: the params set that `next_offset` belongs to.
    param_variant: int = 0


# A constituent or pledge can be deleted between the parent listing and the child request.
_IGNORE_NOT_FOUND = create_response_hooks([{"status_code": 404, "action": "ignore"}], resource_name="bloomerang")


def _flatten_audit_trail(item: dict[str, Any]) -> dict[str, Any]:
    """Promote AuditTrail.CreatedDate/LastModifiedDate onto the row root.

    Every endpoint except Appeals, Campaigns, Funds, Phones, Users, Tributes, Processors, Groups,
    WalletItems, and EmailInterests nests its timestamps under an `AuditTrail` object; flattening
    them makes `CreatedDate` usable as a partition key and `LastModifiedDate` usable as the
    incremental cursor column.
    """
    audit_trail = item.pop("AuditTrail", None)
    if isinstance(audit_trail, dict):
        item["CreatedDate"] = audit_trail.get("CreatedDate")
        item["LastModifiedDate"] = audit_trail.get("LastModifiedDate")
    return item


def _drop_fields(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    for name in fields:
        item.pop(name, None)
    return item


def _format_last_modified(value: Any) -> str:
    """Format an incremental cursor as the ISO-8601 UTC string Bloomerang's `lastModified` filter expects."""
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _build_params(
    config: BloomerangEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> dict[str, Any]:
    params: dict[str, Any] = dict(config.extra_params)
    if config.supports_incremental and should_use_incremental_field and db_incremental_field_last_value:
        params.update(
            {
                "lastModified": _format_last_modified(db_incremental_field_last_value),
                "orderBy": "LastModifiedDate",
                "orderDirection": "Asc",
            }
        )
    elif config.supports_sort:
        # Explicit stable sort even for full refresh: Bloomerang's own default order direction
        # varies by endpoint (Transactions defaults to Desc), so an unstated default can't be
        # relied on to keep page boundaries stable as rows are inserted mid-sync.
        params.update({"orderBy": config.sort_field, "orderDirection": "Asc"})
    return params


def _paginator() -> OffsetPaginator:
    return OffsetPaginator(
        limit=PAGE_SIZE,
        offset_param="skip",
        limit_param="take",
        # TotalFiltered reflects whatever filters we send (e.g. lastModified); it equals the
        # unfiltered Total when we send none.
        total_path="TotalFiltered",
    )


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": BASE_URL,
        "headers": {"Accept": "application/json"},
        "auth": {"type": "api_key", "name": "X-Api-Key", "api_key": api_key, "location": "header"},
        # `capture=False`: Constituents, Transactions, Interactions, Notes, and Tasks carry donor PII
        # and free-form notes that the name-based sample scrubbers can't recognise, so
        # keep every response body out of HTTP sample storage. Requests stay metered and logged.
        "session": make_tracked_session(redact_values=(api_key,), capture=False),
        # `X-Api-Key` isn't the standard Authorization header, which `requests` strips on a
        # cross-origin redirect, so a hostile redirect could otherwise harvest it — disable
        # redirects for production syncs the same way the credential probe below already does.
        "allow_redirects": False,
        "paginator": _paginator(),
    }


def _rest_client(api_key: str) -> RESTClient:
    return RESTClient(
        base_url=BASE_URL,
        headers={"Accept": "application/json"},
        auth=APIKeyAuth(api_key=api_key, name="X-Api-Key", location="header"),
        # Same reasons as `_client_config`: donor PII stays out of samples, and no redirects.
        session=make_tracked_session(redact_values=(api_key,), capture=False),
        allow_redirects=False,
    )


def _parent_ids(row: dict[str, Any], fanout: BloomerangFanoutConfig) -> list[int]:
    if fanout.designation_type is None:
        ids = [row.get("Id")]
    else:
        ids = [
            designation.get("Id")
            for designation in row.get("Designations") or []
            if isinstance(designation, dict) and designation.get("Type") == fanout.designation_type
        ]
    return [parent_id for parent_id in ids if isinstance(parent_id, int)]


def _fanout_rows(
    client: RESTClient,
    config: BloomerangEndpointConfig,
    fanout: BloomerangFanoutConfig,
    resumable_source_manager: ResumableSourceManager[BloomerangResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Read the child endpoint for each parent, one parent page at a time.

    The resume state is a position in the parent list, not the framework's fan-out state, which
    keeps a list of every finished parent and grows with the size of the donor database.
    """
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    offset = resume.next_offset if resume else 0
    first_parent = resume.parent_index if resume else 0
    child_has_more_pages = False

    def track_child_page(_state: Optional[dict[str, Any]], has_next_page: bool) -> None:
        nonlocal child_has_more_pages
        child_has_more_pages = has_next_page

    for parent_page in client.paginate(
        path=fanout.parent_path,
        params=dict(fanout.parent_params),
        paginator=_paginator(),
        data_selector="Results",
        data_selector_required=True,
        initial_paginator_state={"offset": offset} if resume else None,
    ):
        resumable_source_manager.safe_point()
        parent_ids = [
            parent_id for row in parent_page if isinstance(row, dict) for parent_id in _parent_ids(row, fanout)
        ]
        for index in range(first_parent, len(parent_ids)):
            parent_id = parent_ids[index]
            after_parent = (
                BloomerangResumeConfig(next_offset=offset, parent_index=index + 1)
                if index + 1 < len(parent_ids)
                else BloomerangResumeConfig(next_offset=offset + PAGE_SIZE)
            )
            yielded = False
            for child_page in client.paginate(
                path=config.path.replace("{id}", str(parent_id)),
                paginator=_paginator(),
                data_selector="Results",
                data_selector_required=True,
                hooks=_IGNORE_NOT_FOUND,
                page_state_hook=track_child_page,
            ):
                rows = [{**row, fanout.parent_id_column: parent_id} for row in child_page if isinstance(row, dict)]
                if not rows:
                    continue
                # A parent with child pages still to read is read again from its first page.
                resumable_source_manager.save_state(
                    BloomerangResumeConfig(next_offset=offset, parent_index=index)
                    if child_has_more_pages
                    else after_parent
                )
                yield rows
                yielded = True
            if not yielded:
                resumable_source_manager.safe_point()
        first_parent = 0
        offset += PAGE_SIZE


def _param_variant_rows(
    client: RESTClient,
    config: BloomerangEndpointConfig,
    resumable_source_manager: ResumableSourceManager[BloomerangResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    first_variant = resume.param_variant if resume else 0
    next_offset: Optional[int] = None

    def track_page(state: Optional[dict[str, Any]], has_next_page: bool) -> None:
        nonlocal next_offset
        offset = state.get("offset") if state else None
        next_offset = int(offset) if has_next_page and offset is not None else None

    for variant_index in range(first_variant, len(config.param_variants)):
        for page in client.paginate(
            path=config.path,
            params={**config.extra_params, **config.param_variants[variant_index]},
            paginator=_paginator(),
            data_selector="Results",
            data_selector_required=True,
            initial_paginator_state={"offset": resume.next_offset}
            if resume is not None and variant_index == first_variant
            else None,
            page_state_hook=track_page,
        ):
            rows = [row for row in page if isinstance(row, dict)]
            if config.has_audit_trail:
                rows = [_flatten_audit_trail(row) for row in rows]
            if not rows:
                resumable_source_manager.safe_point()
                continue
            if next_offset is not None:
                resumable_source_manager.save_state(
                    BloomerangResumeConfig(next_offset=next_offset, param_variant=variant_index)
                )
            elif variant_index + 1 < len(config.param_variants):
                resumable_source_manager.save_state(
                    BloomerangResumeConfig(next_offset=0, param_variant=variant_index + 1)
                )
            yield rows


def _source_response(config: BloomerangEndpointConfig, items: Callable[[], Any]) -> SourceResponse:
    return SourceResponse(
        name=config.name,
        items=items,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode="asc",
    )


def bloomerang_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BloomerangResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = BLOOMERANG_ENDPOINTS[endpoint]
    fanout = config.fanout
    if fanout is not None:
        client = _rest_client(api_key)
        return _source_response(config, lambda: _fanout_rows(client, config, fanout, resumable_source_manager))
    if config.param_variants:
        client = _rest_client(api_key)
        return _source_response(config, lambda: _param_variant_rows(client, config, resumable_source_manager))

    is_incremental = config.supports_incremental and should_use_incremental_field

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resource_defaults": {
            "write_disposition": {"disposition": "merge", "strategy": "upsert"} if is_incremental else "replace",
        },
        "resources": [
            {
                "name": endpoint,
                "table_name": endpoint.lower(),
                "endpoint": {
                    "path": config.path,
                    "params": _build_params(config, should_use_incremental_field, db_incremental_field_last_value),
                    "data_selector": "Results",
                },
                "table_format": "delta",
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"offset": resume.next_offset}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Only persist when there's a next page to resume to; the Redis TTL handles cleanup on
        # completion, and saving after the page is yielded means a crash re-yields (merge dedupes)
        # rather than skips it.
        if state and state.get("offset") is not None:
            resumable_source_manager.save_state(BloomerangResumeConfig(next_offset=int(state["offset"])))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    if config.has_audit_trail:
        resource = resource.add_map(_flatten_audit_trail)
    if config.drop_fields:
        drop_fields = config.drop_fields
        resource = resource.add_map(lambda item: _drop_fields(item, drop_fields))

    return _source_response(config, lambda: resource)


def validate_credentials(api_key: str) -> tuple[bool, int | None]:
    return validate_via_probe(
        # `capture=False`: the probe hits `/constituents`, which returns the same donor record
        # shape as the real sync — keep it out of HTTP sample storage too.
        lambda: make_tracked_session(headers={"Accept": "application/json"}, redact_values=(api_key,), capture=False),
        f"{BASE_URL}/constituents",
        headers={"X-Api-Key": api_key},
        # X-Api-Key isn't the standard Authorization header, which `requests` strips on a
        # cross-origin redirect; disable redirects so a hostile redirect can't harvest it.
        allow_redirects=False,
        ok_statuses=(200,),
    )
