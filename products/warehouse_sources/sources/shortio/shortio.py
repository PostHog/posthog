from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

import structlog
from requests import Request, Response

from products.warehouse_sources.sources.sdk import (
    Endpoint,
    EndpointResource,
    JSONResponseCursorPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    format_datetime,
    frozen,
    make_tracked_session,
    rest_api_resources,
    validate_via_probe,
)
from products.warehouse_sources.sources.shortio.settings import SHORTIO_ENDPOINTS

logger = structlog.get_logger(__name__)

SHORTIO_BASE_URL = "https://api.short.io"
# Cheap endpoint used to confirm an API key is genuine. The key is account-wide, so one probe
# validates access to the domain list.
DEFAULT_PROBE_PATH = "/api/domains"

# The top endpoints rank values by clicks and default to 10 values.
TOP_LIMIT = 100
TOP_DIMENSIONS = ("country", "city", "browser", "os", "refhost", "social", "utm_source", "utm_medium", "utm_campaign")
# A link has one path, so path rankings only apply to a whole domain.
DOMAIN_TOP_DIMENSIONS = ("path", *TOP_DIMENSIONS)
# The documented maximum page size of the tag list.
TAGS_PAGE_SIZE = 300
# Short.io's docs do not say when raw clicks honor the beforeDate cursor. The n8n-nodes-shortio client
# observed that "total" ignores it and that a custom period with ISO millisecond dates honors it:
# https://github.com/t0mer/n8n-nodes-shortio/blob/23e8f92561d44fc0eaf296d303b5ea85f8b6f5da/nodes/ShortIoTrigger/ShortIoTrigger.node.ts#L100-L104
# So pagination asks for a custom period that starts before any Short.io domain existed.
CLICKS_START_DATE = "2010-01-01T00:00:00.000Z"
# Each sync reads the whole click history, so pages are large. The Airbyte Short.io connector also
# requests 1,000 raw clicks per page.
CLICKS_PAGE_SIZE = 1000
# Bounds the full-history walk of one domain in one sync to about a million clicks.
MAX_CLICK_PAGES = 1000


def _auth_headers(api_key: str) -> dict[str, str]:
    # Short.io expects the raw secret API key in the Authorization header — no `Bearer` prefix.
    return {"Authorization": api_key, "Accept": "application/json"}


@frozen
class ShortioResumeConfig:
    paginator_state: dict[str, Any]


class StatisticsPaginator(SinglePagePaginator):
    def init_request(self, request: Request) -> None:
        # Dependent REST resources do not forward endpoint.json to the child request.
        request.json = {"period": "total", "tz": "UTC", "clicksChartInterval": "day"}


# The by_interval reference documents "clickStatistics", but the live API returns "clicksStatistics".
INTERVAL_STATISTICS_KEYS = ("clicksStatistics", "clickStatistics")


def _invalid_interval_statistics(body: object) -> ValueError:
    keys = (
        sorted(key for key in body if not key.startswith("_"))[:20] if isinstance(body, dict) else type(body).__name__
    )
    return ValueError(
        f"Short.io returned interval statistics in an unknown shape (body keys: {keys}). "
        "The API response shape may have changed."
    )


class IntervalStatisticsPaginator(StatisticsPaginator):
    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        # The interval resources select the whole body, so a null or list body would sync no rows
        # without reaching the row mapper that checks the shape.
        if response.content.strip() and not (data and len(data) == 1 and isinstance(data[0], dict)):
            raise _invalid_interval_statistics(response.json())
        super().update_state(response, data)


class TopPaginator(SinglePagePaginator):
    def init_request(self, request: Request) -> None:
        # Dependent resources format only the path for each parent row, so the dimension rides in
        # the query and moves to the body here.
        url = urlsplit(request.url)
        query = parse_qs(url.query)
        dimension = query.pop("column")[0]
        request.url = urlunsplit(url._replace(query=urlencode(query, doseq=True)))
        request.json = {"period": "total", "tz": "UTC", "column": dimension, "limit": TOP_LIMIT}


class LastClicksPaginator(StatisticsPaginator):
    def __init__(self) -> None:
        super().__init__()
        self.before_date: str | None = None
        self.limit = CLICKS_PAGE_SIZE
        self.pages = 0

    def init_request(self, request: Request) -> None:
        end_date = format_datetime(datetime.now(UTC), "iso_z_millis")
        request.json = {"period": "custom", "startDate": CLICKS_START_DATE, "endDate": end_date, "tz": "UTC"}
        self.update_request(request)

    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        if not data:
            self._has_next_page = False
            return
        full_page = len(data) >= self.limit
        if self.before_date is not None:
            if any(row["dt"] > self.before_date for row in data):
                raise ValueError("Short.io click pagination did not advance")
            # An inclusive boundary can repeat the complete timestamp group already yielded.
            data[:] = [row for row in data if row["dt"] < self.before_date]
        if not data:
            if full_page:
                self._expand_page(data)
            else:
                self._has_next_page = False
            return
        before_date = min(row["dt"] for row in data)
        if full_page:
            # Keep the oldest timestamp for the next request because this page may split its clicks.
            complete_rows = [row for row in data if row["dt"] > before_date]
            if not complete_rows:
                self._expand_page(data)
                return
            data[:] = complete_rows
            before_date = min(row["dt"] for row in data)
        self.before_date = before_date
        self.limit = CLICKS_PAGE_SIZE
        self.pages += 1
        if self.pages >= MAX_CLICK_PAGES:
            logger.warning(
                "Short.io click page cap reached; older clicks skipped",
                url=response.url,
                pages=self.pages,
                before_date=before_date,
            )
            self._has_next_page = False

    def _expand_page(self, data: list[Any]) -> None:
        # Bound memory use and fail instead of dropping an oversized timestamp group.
        if self.limit >= 10000:
            raise ValueError("Short.io returned too many clicks at one timestamp to paginate safely")
        self.limit = min(self.limit * 2, 10000)
        data.clear()

    def update_request(self, request: Request) -> None:
        request.json = {**(request.json or {}), "limit": self.limit}
        if self.before_date is not None:
            request.json = {**(request.json or {}), "beforeDate": self.before_date}

    def get_resume_state(self) -> dict[str, Any] | None:
        if not self.has_next_page:
            return None
        return {"before_date": self.before_date, "limit": self.limit, "pages": self.pages}

    def set_resume_state(self, state: dict[str, Any]) -> None:
        self.before_date = state.get("before_date")
        self.limit = state.get("limit", CLICKS_PAGE_SIZE)
        self.pages = state.get("pages", 0)


class LinksBatchPaginator(JSONResponseCursorPaginator):
    def __init__(self) -> None:
        super().__init__(cursor_path="nextPageToken", cursor_param="pageToken", raise_on_repeated_cursor=True)

    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        super().update_state(response, data)
        if data:
            # The child resolves one request per row, so expose each links page as one batch.
            data[:] = [{"api_id": quote(",".join(str(row["idString"]) for row in data), safe="")}]


def _link_row(row: dict[str, Any]) -> dict[str, Any]:
    row.pop("password", None)
    row["domain_id"] = row.pop("_domains_id")
    return row


def _link_parent_row(row: dict[str, Any]) -> dict[str, Any]:
    row = _link_row(row)
    row["api_id"] = quote(str(row["idString"]), safe="")
    return row


def _click_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    domain_id = row.pop("_links_domain_id")
    if any(not isinstance(clicks, int | float) or isinstance(clicks, bool) for clicks in row.values()):
        raise ValueError("Short.io returned an invalid link click count")
    return [{"domain_id": domain_id, "link_id": link_id, "clicks": clicks} for link_id, clicks in row.items()]


def _interval_points(body: dict[str, Any]) -> list[dict[str, Any]]:
    key = next((key for key in INTERVAL_STATISTICS_KEYS if key in body), None)
    if key is None:
        raise _invalid_interval_statistics(body)
    statistics = body[key]
    if statistics is None:
        return []
    if isinstance(statistics, dict):
        # Unconfirmed: no live interval response has been seen. This branch guesses the
        # {"datasets": [{"data": [...]}]} wrapper of Short.io's other click charts. The primary key
        # holds one series, so a second dataset fails instead of being dropped.
        datasets = statistics.get("datasets")
        if datasets == []:
            return []
        if not isinstance(datasets, list) or len(datasets) != 1 or not isinstance(datasets[0], dict):
            raise _invalid_interval_statistics(body)
        statistics = datasets[0].get("data")
    if not isinstance(statistics, list) or not all(isinstance(point, dict) for point in statistics):
        raise _invalid_interval_statistics(body)
    return statistics


def _link_interval_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    parent = {"domain_id": row.pop("_links_domain_id"), "link_id": row.pop("_links_idString")}
    return [{**point, **parent} for point in _interval_points(row)]


def _domain_interval_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    domain_id = row.pop("_domains_id")
    return [{**point, "domain_id": domain_id} for point in _interval_points(row)]


def _domain_stat_row(row: dict[str, Any]) -> dict[str, Any]:
    row["domain_id"] = row.pop("_domains_id")
    return row


def _domain_top_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "domain_id": row.pop("_domains_id"),
        "dimension": row.pop("_domains_dimension"),
        "value": row.pop("column"),
        **row,
    }


def _link_top_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "domain_id": row.pop("_links_domain_id"),
        "link_id": row.pop("_links_idString"),
        "dimension": row.pop("_links_dimension"),
        "value": row.pop("column"),
        **row,
    }


def _with_dimensions(row: dict[str, Any], dimensions: tuple[str, ...]) -> list[dict[str, Any]]:
    return [{**row, "dimension": dimension} for dimension in dimensions]


def _domain_top_parent_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    return _with_dimensions(row, DOMAIN_TOP_DIMENSIONS)


def _link_top_parent_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    return _with_dimensions(_link_parent_row(row), TOP_DIMENSIONS)


def _domain_resource(endpoint: str) -> EndpointResource:
    domain_params: dict[str, Any] = {"domain_id": {"type": "resolve", "resource": "domains", "field": "id"}}
    child_endpoint: Endpoint = {
        "path": SHORTIO_ENDPOINTS[endpoint].path,
        "method": "POST",
        "params": domain_params,
        "data_selector_required": True,
    }
    resource: EndpointResource = {
        "name": endpoint,
        "endpoint": child_endpoint,
        "include_from_parent": ["id"],
        "data_map": _domain_stat_row,
    }
    if endpoint == "last_clicks":
        child_endpoint["paginator"] = LastClicksPaginator()
    elif endpoint == "domain_by_interval":
        child_endpoint.update({"paginator": IntervalStatisticsPaginator(), "data_selector": "$"})
        resource["data_map"] = _domain_interval_rows
    else:
        domain_params["dimension"] = {"type": "resolve", "resource": "domains", "field": "dimension"}
        child_endpoint["paginator"] = TopPaginator()
        resource.update({"include_from_parent": ["id", "dimension"], "data_map": _domain_top_row})
    return resource


def _resources(endpoint: str) -> list[EndpointResource]:
    domains: EndpointResource = {
        "name": "domains",
        "endpoint": {"path": "/api/domains", "data_selector_required": True},
    }
    resources: list[EndpointResource] = [domains]
    if endpoint == "domains":
        return resources
    if endpoint in ("last_clicks", "domain_by_interval", "domain_top"):
        if endpoint == "domain_top":
            domains["data_map"] = _domain_top_parent_rows
        resources.append(_domain_resource(endpoint))
        return resources

    if endpoint == "tags":
        resources.append(
            {
                "name": "tags",
                "endpoint": {
                    "path": SHORTIO_ENDPOINTS["tags"].path,
                    "params": {
                        "domain_id": {"type": "resolve", "resource": "domains", "field": "id"},
                        "limit": TAGS_PAGE_SIZE,
                    },
                    "data_selector": "tags",
                    "data_selector_required": True,
                    "paginator": JSONResponseCursorPaginator(
                        cursor_path="nextPageToken", cursor_param="pageToken", raise_on_repeated_cursor=True
                    ),
                },
                "include_from_parent": ["id"],
                "data_map": _domain_stat_row,
            }
        )
        return resources

    link_parent_map = {"links": _link_row, "link_clicks": _link_row, "link_top": _link_top_parent_rows}

    resources.append(
        {
            "name": "links",
            "endpoint": {
                "path": SHORTIO_ENDPOINTS["links"].path,
                "params": {
                    "domain_id": {"type": "resolve", "resource": "domains", "field": "id"},
                    "limit": 150,
                },
                "data_selector": "links",
                "data_selector_required": True,
                "paginator": LinksBatchPaginator()
                if endpoint == "link_clicks"
                else JSONResponseCursorPaginator(
                    cursor_path="nextPageToken", cursor_param="pageToken", raise_on_repeated_cursor=True
                ),
            },
            "include_from_parent": ["id"],
            "data_map": link_parent_map.get(endpoint, _link_parent_row),
        }
    )
    if endpoint == "links":
        return resources

    stats_params: dict[str, Any] = {
        "link_id": {"type": "resolve", "resource": "links", "field": "api_id"},
    }
    stats_endpoint: Endpoint = {
        "path": SHORTIO_ENDPOINTS[endpoint].path,
        "params": stats_params,
        "paginator": SinglePagePaginator(),
    }
    resource: EndpointResource = {
        "name": endpoint,
        "endpoint": stats_endpoint,
        "include_from_parent": ["domain_id"],
        "data_map": _click_rows,
    }
    if endpoint == "link_clicks":
        stats_params["domain_id"] = {"type": "resolve", "resource": "links", "field": "domain_id"}
        stats_endpoint["data_selector"] = "$"
    elif endpoint == "link_top":
        stats_params["dimension"] = {"type": "resolve", "resource": "links", "field": "dimension"}
        stats_endpoint.update({"method": "POST", "data_selector_required": True, "paginator": TopPaginator()})
        resource["include_from_parent"] = ["domain_id", "idString", "dimension"]
        resource["data_map"] = _link_top_row
    else:
        stats_endpoint.update(
            {
                "method": "POST",
                "data_selector": "$",
                "data_selector_required": True,
                "paginator": IntervalStatisticsPaginator(),
            }
        )
        resource["include_from_parent"] = ["domain_id", "idString"]
        resource["data_map"] = _link_interval_rows
    resources.append(resource)
    return resources


def shortio_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[ShortioResumeConfig],
) -> SourceResponse:
    config = SHORTIO_ENDPOINTS[endpoint]

    rest_config: RESTAPIConfig = {
        "client": {
            "base_url": SHORTIO_BASE_URL,
            # Only the non-secret Accept header is set here; the raw key rides in Authorization via
            # the framework auth config so its value is redacted from logs and error messages.
            "headers": {"Accept": "application/json"},
            # Short.io expects the raw secret key in Authorization — no `Bearer` prefix.
            "auth": {"type": "api_key", "api_key": api_key, "name": "Authorization", "location": "header"},
            # The domain list has no pagination, so a single request returns the whole collection.
            "paginator": SinglePagePaginator(),
        },
        "resource_defaults": {},
        "resources": [*_resources(endpoint)],
    }

    state = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    def save_state(paginator_state: dict[str, Any] | None) -> None:
        if paginator_state is not None:
            resumable_source_manager.save_state(ShortioResumeConfig(paginator_state=paginator_state))

    resource = rest_api_resources(
        rest_config,
        team_id,
        job_id,
        None,
        resume_hook=save_state,
        initial_paginator_state=state.paginator_state if state else None,
    )[-1]

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        column_hints=resource.column_hints,
        on_complete=resumable_source_manager.clear_state,
    )


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        f"{SHORTIO_BASE_URL}{DEFAULT_PROBE_PATH}",
        headers=_auth_headers(api_key),
    )
    if ok:
        return True, None
    if status in (401, 403):
        return False, "Invalid Short.io API key"
    if status is None:
        return False, "Could not connect to Short.io. Please try again."
    return False, f"Short.io returned HTTP {status}"
