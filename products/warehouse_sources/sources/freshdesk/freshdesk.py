import dataclasses
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from typing import Any, Optional, cast
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlsplit

from requests import Response
from requests.auth import HTTPBasicAuth

from products.warehouse_sources.sources.freshdesk.settings import (
    FRESHDESK_ENDPOINTS,
    IGNORE_DELETED_PARENT,
    FreshdeskChainedFanoutConfig,
    FreshdeskEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BaseNextUrlPaginator,
    BasePaginator,
    ClientConfig,
    DependentEndpointConfig,
    Endpoint,
    EndpointResource,
    HeaderLinkPaginator,
    JSONResponsePaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    build_chained_resource,
    build_dependent_resource,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

VALIDATE_TIMEOUT = 10


@dataclasses.dataclass
class FreshdeskResumeConfig:
    next_url: str


def normalize_subdomain(domain: str) -> str:
    """Accept either a bare subdomain ("acme") or a full host ("acme.freshdesk.com")."""
    domain = domain.strip().removeprefix("https://").removeprefix("http://")
    domain = domain.split("/")[0]
    return domain.removesuffix(".freshdesk.com")


def _base_url(subdomain: str) -> str:
    return f"https://{normalize_subdomain(subdomain)}.freshdesk.com"


class FreshdeskCustomObjectsPaginator(BaseNextUrlPaginator):
    """Follows `_links.next.href`, which is relative to `/api/v2/custom_objects`, not to the host."""

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.links_base_url = f"{base_url}/api/v2/custom_objects"

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        try:
            next_link = response.json().get("_links", {}).get("next")
        except Exception:
            next_link = None
        href = next_link.get("href") if isinstance(next_link, dict) else next_link
        # The last page can still carry a next link, with an empty `next_token`.
        if not isinstance(href, str) or not parse_qs(urlsplit(href).query).get("next_token"):
            self._advance_to(None)
            return
        self._advance_to(href if href.startswith("http") else f"{self.links_base_url}{href}")

    def __str__(self) -> str:
        return "FreshdeskCustomObjectsPaginator"


class FreshdeskPageCapError(Exception):
    pass


class FreshdeskWindowedPaginator(HeaderLinkPaginator):
    """Follows the `Link` header, and starts a new `updated_since` window at the page cap.

    Freshdesk answers 400 for a `page` past the cap. The rows come in ascending `updated_at`, so
    the next window starts at the `updated_at` of the last row read. `updated_since` is
    inclusive, so rows updated in that same second come again; an incremental merge dedupes
    them on `id`.
    """

    def __init__(self, updated_since_param: str, max_pages: int) -> None:
        super().__init__()
        self.updated_since_param = updated_since_param
        self.max_pages = max_pages

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        next_link = response.links.get(self.links_next_key)
        next_url = next_link.get("url") if next_link else None
        if next_url and isinstance(response.url, str):
            next_url = urljoin(response.url, next_url)
            if _page_number(next_url) > self.max_pages:
                next_url = self._next_window_url(next_url, response.url, data)
        self._advance_to(next_url, response.url)

    def _next_window_url(self, next_url: str, current_url: str, data: Optional[list[Any]]) -> str:
        last_row = data[-1] if data else None
        last_updated_at = _parse_timestamp(last_row.get("updated_at") if isinstance(last_row, dict) else None)
        window_start = _parse_timestamp(_query_value(current_url, self.updated_since_param))
        # Without a later timestamp, the new window would start where this one did and loop.
        if last_updated_at is None or (window_start is not None and last_updated_at <= window_start):
            raise FreshdeskPageCapError(
                f"Freshdesk returns at most {self.max_pages} pages for one query, and the rows on "
                "the last page do not carry a later updated_at to start the next window from."
            )
        parts = urlsplit(next_url)
        query = [
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key not in ("page", self.updated_since_param)
        ]
        query.append((self.updated_since_param, _format_updated_since(last_updated_at)))
        return parts._replace(query=urlencode(query)).geturl()

    def __str__(self) -> str:
        return f"FreshdeskWindowedPaginator(max_pages={self.max_pages})"


def _query_value(url: str, name: str) -> Optional[str]:
    values = parse_qs(urlsplit(url).query).get(name)
    return values[0] if values else None


def _page_number(url: str) -> int:
    page = _query_value(url, "page")
    return int(page) if page and page.isdigit() else 1


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _paginator(config: FreshdeskEndpointConfig, base_url: str) -> Optional[BasePaginator]:
    """Returns ``None`` for the client default, the `Link` header paginator."""
    if config.max_pages is not None and config.updated_since_param is not None:
        return FreshdeskWindowedPaginator(config.updated_since_param, config.max_pages)
    if config.pagination == "paging_next":
        return JSONResponsePaginator(next_url_path="paging.next")
    if config.pagination == "custom_objects":
        return FreshdeskCustomObjectsPaginator(base_url)
    return None


def _page_size_params(config: FreshdeskEndpointConfig) -> dict[str, Any]:
    return {config.page_size_param: config.page_size} if config.page_size_param else {}


def _endpoint_extra(config: FreshdeskEndpointConfig, base_url: str) -> Endpoint:
    extra: Endpoint = {}
    paginator = _paginator(config, base_url)
    if paginator is not None:
        extra["paginator"] = paginator
    if config.data_key:
        extra["data_selector"] = config.data_key
    return extra


def _format_updated_since(value: Any) -> str:
    """Format an incremental cursor value as the ISO 8601 UTC string Freshdesk expects."""
    if isinstance(value, datetime):
        utc = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _build_params(
    config: FreshdeskEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> dict[str, Any]:
    params = _page_size_params(config)
    params.update(config.extra_params)
    params.update(_updated_since_params(config, should_use_incremental_field, db_incremental_field_last_value))
    return params


def _updated_since_params(
    config: FreshdeskEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> dict[str, str]:
    if config.updated_since_param is None:
        return {}
    if should_use_incremental_field and db_incremental_field_last_value is not None:
        return {config.updated_since_param: _format_updated_since(db_incremental_field_last_value)}
    if config.default_updated_since is not None:
        return {config.updated_since_param: config.default_updated_since}
    return {}


def _client_config(subdomain: str, api_key: str) -> ClientConfig:
    return {
        "base_url": _base_url(subdomain),
        "headers": {"Content-Type": "application/json"},
        # Freshdesk uses HTTP Basic auth with the API key as the username and any
        # non-empty string as the password. Supplied via framework auth so the value
        # is redacted from logs.
        "auth": {"type": "http_basic", "username": api_key, "password": "X"},
        # Freshdesk paginates with an RFC 5988 `Link: ...; rel="next"` header.
        "paginator": HeaderLinkPaginator(),
    }


def _windowed_fanout(
    fanout: DependentEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> DependentEndpointConfig:
    """Bound the parent walk of a child endpoint that has no timestamp filter of its own.

    Without this the child re-fetches every parent's full history each sync. Filtering the
    parent on its own `updated_since` cannot hide a child we still need: Freshdesk touches a
    parent's `updated_at` whenever one of its children changes, so a child newer than the
    watermark only ever hangs off a parent the filter keeps. With no watermark, the parent's
    default window still applies, so a first sync walks every ticket, not the last 30 days.
    """
    parent = FRESHDESK_ENDPOINTS[fanout.parent_name]
    window = _updated_since_params(parent, should_use_incremental_field, db_incremental_field_last_value)
    if not window:
        return fanout

    return dataclasses.replace(fanout, parent_params={**fanout.parent_params, **window})


def _fanout_resource(
    endpoint: str,
    config: FreshdeskEndpointConfig,
    client_config: ClientConfig,
    team_id: int,
    job_id: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    incremental_field: Optional[str],
    resume_hook: Callable[[Optional[dict[str, Any]]], None],
    initial_paginator_state: Optional[dict[str, Any]],
) -> Iterable[Any]:
    assert config.fanout is not None
    parent = FRESHDESK_ENDPOINTS[config.fanout.parent_name]
    fanout = _windowed_fanout(config.fanout, should_use_incremental_field, db_incremental_field_last_value)
    # Parent and child can name their page-size param differently, so each side is sized here
    # instead of through the helper's single shared `page_size_param`.
    fanout = dataclasses.replace(fanout, parent_params={**_page_size_params(parent), **fanout.parent_params})
    base_url = client_config["base_url"]
    return cast(
        Iterable[Any],
        build_dependent_resource(
            endpoint_configs=FRESHDESK_ENDPOINTS,
            child_endpoint=endpoint,
            fanout=fanout,
            client_config=client_config,
            path_format_values={},
            team_id=team_id,
            job_id=job_id,
            db_incremental_field_last_value=db_incremental_field_last_value,
            should_use_incremental_field=should_use_incremental_field,
            incremental_field=incremental_field,
            # No Freshdesk sub-resource takes a timestamp filter, so the cursor binds to no
            # request param. The child still merges on its primary key.
            incremental_config_factory=lambda _field: None,
            page_size_param=None,
            child_params_extra=_page_size_params(config),
            parent_endpoint_extra=_endpoint_extra(parent, base_url) or None,
            child_endpoint_extra=_endpoint_extra(config, base_url) or None,
            resume_hook=resume_hook,
            initial_paginator_state=initial_paginator_state,
        ),
    )


def _chained_fanout_resource(
    endpoint: str,
    config: FreshdeskEndpointConfig,
    client_config: ClientConfig,
    team_id: int,
    job_id: str,
) -> Iterable[Any]:
    """Build a top-level -> fan-out -> ... -> child chain and return the child.

    For example solution categories -> folders -> articles, or discussion categories ->
    forums -> topics -> comments.
    """
    # Walk up from the child to the top-level endpoint; the root has no link to a parent.
    chain: list[tuple[FreshdeskEndpointConfig, Optional[FreshdeskChainedFanoutConfig]]] = []
    current = config
    while current.chained_fanout is not None:
        chain.append((current, current.chained_fanout))
        current = FRESHDESK_ENDPOINTS[current.chained_fanout.parent_name]
    fanout = current.fanout
    if fanout is None:
        raise ValueError(f"'{current.name}' does not fan out from a top-level endpoint")
    chain.append(
        (current, FreshdeskChainedFanoutConfig(fanout.parent_name, fanout.resolve_param, fanout.resolve_field))
    )
    chain.append((FRESHDESK_ENDPOINTS[fanout.parent_name], None))
    chain.reverse()

    def _resource(cfg: FreshdeskEndpointConfig, link: Optional[FreshdeskChainedFanoutConfig]) -> EndpointResource:
        params: dict[str, Any] = {"per_page": cfg.page_size}
        if link is not None:
            params[link.resolve_param] = {"type": "resolve", "resource": link.parent_name, "field": link.resolve_field}
        endpoint_config: Endpoint = {"path": cfg.path, "params": params, "data_selector": cfg.data_key}
        is_child = cfg is config
        if is_child:
            endpoint_config["response_actions"] = IGNORE_DELETED_PARENT
        resource: EndpointResource = {
            "name": cfg.name,
            "table_name": cfg.name,
            "write_disposition": "replace",
            "endpoint": endpoint_config,
            "table_format": "delta",
        }
        if is_child:
            # Every chained child row already carries the ids of its parents.
            resource["include_from_parent"] = []
        return resource

    return build_chained_resource(
        resources=[_resource(cfg, link) for cfg, link in chain],
        child_name=endpoint,
        parent_name=chain[-2][0].name,
        parent_field_renames={},
        client_config=client_config,
        team_id=team_id,
        job_id=job_id,
    )


def freshdesk_source(
    api_key: str,
    subdomain: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[FreshdeskResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: Optional[str] = None,
) -> SourceResponse:
    config = FRESHDESK_ENDPOINTS[endpoint]
    client_config = _client_config(subdomain, api_key)

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"next_url": resume.next_url}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only when a next page remains; save AFTER a page is yielded so a crash re-yields
        # the last page (merge dedupes on primary key) rather than skipping it.
        if state and state.get("next_url"):
            resumable_source_manager.save_state(FreshdeskResumeConfig(next_url=state["next_url"]))

    resource: Iterable[Any]
    if config.chained_fanout is not None:
        resource = _chained_fanout_resource(endpoint, config, client_config, team_id, job_id)
    elif config.fanout is not None:
        resource = _fanout_resource(
            endpoint,
            config,
            client_config,
            team_id,
            job_id,
            should_use_incremental_field,
            db_incremental_field_last_value,
            incremental_field,
            save_checkpoint,
            initial_paginator_state,
        )
    else:
        endpoint_config: Endpoint = {
            "path": config.path,
            "params": _build_params(config, should_use_incremental_field, db_incremental_field_last_value),
            # Most list endpoints return a bare array; a few (e.g. skills) wrap it in an object.
            "data_selector": config.data_key,
        }
        paginator = _paginator(config, client_config["base_url"])
        if paginator is not None:
            endpoint_config["paginator"] = paginator
        rest_config: RESTAPIConfig = {
            "client": client_config,
            "resources": [{"name": endpoint, "endpoint": endpoint_config}],
        }
        resource = rest_api_resource(
            rest_config,
            team_id,
            job_id,
            db_incremental_field_last_value if should_use_incremental_field else None,
            resume_hook=save_checkpoint,
            initial_paginator_state=initial_paginator_state,
        )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1 if config.partition_key else None,
        partition_size=1 if config.partition_key else None,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="week" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def validate_credentials(subdomain: str, api_key: str) -> Optional[int]:
    """Probe the Freshdesk API. Returns the HTTP status code, or ``None`` on a connection error."""
    url = f"{_base_url(subdomain)}/api/v2/tickets?per_page=1"
    _ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        url,
        auth=HTTPBasicAuth(api_key, "X"),
        timeout=VALIDATE_TIMEOUT,
    )
    return status
