import dataclasses
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, Optional, cast
from urllib.parse import urlsplit

from requests import Response

from products.warehouse_sources.sources.invoiced.settings import INVOICED_ENDPOINTS, InvoicedEndpointConfig
from products.warehouse_sources.sources.sdk import (
    ClientConfig,
    Endpoint,
    HeaderLinkPaginator,
    HttpBasicAuth,
    IncrementalField,
    Resource,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

INVOICED_BASE_URL = "https://api.invoiced.com"
INVOICED_HOST = "api.invoiced.com"
# List endpoints paginate GitHub-style (page/per_page + Link header) in pages of up to 100.
PAGE_SIZE = 100
# Cheap list endpoint used to confirm an API key is genuine. Invoiced API keys are
# account-wide, so one probe validates access to every list endpoint.
DEFAULT_PROBE_PATH = "/customers"


class InvoicedUntrustedURLError(Exception):
    """A pagination URL (resumed or upstream) pointed somewhere other than the Invoiced API."""


def _validate_pagination_url(url: str) -> str:
    """Pin every authenticated request to the Invoiced API origin.

    Both resumed `next_url` values (loaded from Redis) and upstream `Link` header URLs are followed
    verbatim with the customer's API key installed as HTTP Basic auth. Validating the scheme and host
    keeps a poisoned resume state or a hostile upstream response from retargeting the request at
    another host and leaking the key (SSRF). Returns the URL unchanged when it is trusted.
    """
    parts = urlsplit(url)
    if not (parts.scheme == "https" and parts.netloc == INVOICED_HOST):
        raise InvoicedUntrustedURLError(f"Refusing to follow pagination URL outside {INVOICED_BASE_URL}")
    return url


class InvoicedLinkPaginator(HeaderLinkPaginator):
    """`HeaderLinkPaginator` that pins every followed or resumed next-page URL to the Invoiced API.

    Fan-out resume state nests the parent and child URLs, so they are checked here rather than in
    the checkpoint hook. Rejecting a URL in `update_state` keeps it out of the saved state too.
    """

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        super().update_state(response, data)
        if self._has_next_page and self._next_url:
            _validate_pagination_url(self._next_url)

    def set_resume_state(self, state: dict[str, Any]) -> None:
        next_url = state.get("next_url")
        if next_url is not None:
            _validate_pagination_url(next_url)
        super().set_resume_state(state)


@dataclasses.dataclass(frozen=False)
class InvoicedResumeConfig:
    # Full URL of the next page, taken verbatim from the Link header's rel="next". It carries
    # the original request's per_page/sort/updated_after params, so a crashed sync resumes from
    # the page after the last one yielded; merge dedupes the re-pulled page on `id`.
    next_url: str | None = None
    # Fan-out endpoints only: the framework's per-parent checkpoint.
    fanout_state: dict[str, Any] | None = None


@dataclasses.dataclass(frozen=True)
class _FanoutEndpoint:
    """The endpoint shape `build_dependent_resource` reads. Fan-out children are full refresh."""

    name: str
    path: str
    page_size: int = PAGE_SIZE
    incremental_fields: list[IncrementalField] = dataclasses.field(default_factory=list)
    default_incremental_field: str | None = None


def _to_unix_timestamp(value: Any) -> int:
    """Convert an incremental cursor to the UNIX epoch integer `updated_after` expects."""
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return int(dt.timestamp())
    if isinstance(value, date):
        return int(datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp())
    return int(value)


def _client_config(api_key: str) -> ClientConfig:
    return {
        "base_url": INVOICED_BASE_URL,
        "headers": {"Accept": "application/json"},
        # Invoiced authenticates via HTTP Basic with the API key as the username and a blank
        # password. The framework applies (and redacts) it, so no hand-built Authorization header.
        "auth": HttpBasicAuth(username=api_key, password=""),
        # Pin every request — including paginator next-page links and seeded resume URLs — to the
        # Invoiced API host, and reject any 3xx, so a spoofed link or redirect can't retarget the
        # authenticated request at another origin (SSRF). The scheme/host guard on resume URLs
        # adds the https-downgrade rejection host-pinning alone would miss.
        "allowed_hosts": [],
        "allow_redirects": False,
    }


def _skip_parents_without(field: str) -> Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]:
    def _keep(row: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
        return row if row.get(field) is not None else []

    return _keep


def _fanout_source(
    api_key: str,
    endpoint: str,
    config: InvoicedEndpointConfig,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[InvoicedResumeConfig],
) -> SourceResponse:
    """Walk the parent collection, then request this endpoint once per parent row (full refresh)."""
    assert config.fanout is not None
    parent_name = config.fanout.parent_name

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.fanout_state:
            initial_paginator_state = resume.fanout_state

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        resumable_source_manager.save_state(InvoicedResumeConfig(fanout_state=state))

    child_endpoint_extra: Endpoint = (
        {"paginator": "single_page"}
        if config.single_object
        else {"paginator": InvoicedLinkPaginator(), "data_selector_required": True}
    )

    resource = cast(
        Resource,
        build_dependent_resource(
            endpoint_configs={
                parent_name: _FanoutEndpoint(name=parent_name, path=INVOICED_ENDPOINTS[parent_name].path),
                endpoint: _FanoutEndpoint(name=endpoint, path=config.path),
            },
            child_endpoint=endpoint,
            fanout=config.fanout,
            client_config=_client_config(api_key),
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=None,
            page_size_param="per_page",
            parent_endpoint_extra={"paginator": InvoicedLinkPaginator(), "data_selector_required": True},
            child_endpoint_extra=child_endpoint_extra,
            parent_data_map=_skip_parents_without(config.parent_required_field)
            if config.parent_required_field
            else None,
            resume_hook=save_checkpoint,
            initial_paginator_state=initial_paginator_state,
            # Saves the parent listing's page, so a checkpoint stays small and a resume skips the
            # parent pages it already walked.
            resume_parent_pagination=True,
        ),
    )
    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
    )


def invoiced_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[InvoicedResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = INVOICED_ENDPOINTS[endpoint]
    if config.fanout is not None:
        return _fanout_source(api_key, endpoint, config, team_id, job_id, resumable_source_manager)

    # An explicit ascending updated_at sort keeps page traversal deterministic and lets the
    # pipeline checkpoint the incremental watermark per batch (sort_mode="asc"). Only endpoints
    # that document `sort` ("Column to sort by, i.e. name asc") get one.
    params: dict[str, Any] = {"per_page": PAGE_SIZE}
    if config.sort:
        params["sort"] = config.sort

    endpoint_config: Endpoint = {
        "path": config.path,
        "params": params,
        # List endpoints return a top-level JSON array; a non-list body means the response shape
        # changed — fail loud rather than wrapping a stray object as a single row.
        "data_selector_required": True,
        # GitHub-style pagination: the next page lives in the Link header's rel="next".
        "paginator": HeaderLinkPaginator(),
    }

    use_incremental = (
        config.supports_updated_after and should_use_incremental_field and db_incremental_field_last_value is not None
    )
    if use_incremental:
        # Inject the last synced value as the server-side `updated_after` UNIX-timestamp filter so
        # the sync only pulls rows touched since.
        endpoint_config["incremental"] = {
            "start_param": "updated_after",
            "cursor_path": "updated_at",
            "convert": _to_unix_timestamp,
        }

    rest_config: RESTAPIConfig = {
        "client": _client_config(api_key),
        "resources": [
            {
                "name": endpoint,
                "endpoint": endpoint_config,
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None and resume.next_url:
            # Resume state comes from Redis — validate before sending the API key to it.
            initial_paginator_state = {"next_url": _validate_pagination_url(resume.next_url)}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only when a next page remains; save AFTER a page is yielded so a crash re-fetches
        # from the next page (already-yielded pages are persisted) and merge dedupes the re-pulled
        # page on the primary key. The upstream-supplied next URL is validated before it's stored so
        # a hostile Link header aborts the sync instead of poisoning the saved resume state.
        next_url = state.get("next_url") if state else None
        if next_url:
            resumable_source_manager.save_state(InvoicedResumeConfig(next_url=_validate_pagination_url(next_url)))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        db_incremental_field_last_value if use_incremental else None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        # Incremental endpoints request rows with an explicit `sort=updated_at asc`.
        sort_mode="asc",
    )


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    """Probe a single endpoint to validate the API key.

    Invoiced API keys are account-wide, so one probe validates access to every list endpoint.
    """
    ok, status = validate_via_probe(
        # Redirects pinned off on the session so a 3xx can't carry the Basic-auth API key off-host.
        lambda: make_tracked_session(redact_values=(api_key,), allow_redirects=False),
        f"{INVOICED_BASE_URL}{DEFAULT_PROBE_PATH}?per_page=1",
        auth=HttpBasicAuth(username=api_key, password=""),
        timeout=15,
    )
    if ok:
        return True, None
    if status in (401, 403):
        return False, "Invalid Invoiced API key"
    if status is None:
        return False, "Could not connect to Invoiced"
    return False, f"Invoiced returned HTTP {status}"
