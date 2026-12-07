import re
import dataclasses
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional, cast
from urllib.parse import parse_qs, quote, urlsplit

import structlog
from requests import Request, Response
from requests.exceptions import HTTPError

from products.warehouse_sources.sources.bamboohr.settings import (
    BAMBOOHR_ENDPOINTS,
    COMPANY_BENEFITS,
    EMPLOYEE_TABLE_EMPLOYEE_ID,
    EMPLOYEE_TABLE_LAST_CHANGED,
    ENCODED_PARENT_ID,
    GOAL_ID,
    BambooHREndpointConfig,
    ChunkedDateWindow,
)
from products.warehouse_sources.sources.sdk import (
    BaseNextUrlPaginator,
    BasePaginator,
    ClientConfig,
    Endpoint,
    HttpBasicAuth,
    PageNumberPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    parse_datetime_value,
    reach_safe_point,
    rest_api_resource,
    validate_via_probe,
)

# BambooHR's API is served through a single gateway host; the company subdomain is a path segment.
# Confirmed live: the gateway returns 401 (not 404) for the versioned paths in settings.py, so the route
# shape is correct.
BAMBOOHR_API_HOST = "https://api.bamboohr.com/api/gateway.php"
# Basic auth uses the API key as the username and any non-empty string as the password.
BAMBOOHR_BASIC_AUTH_PASSWORD = "x"
# Credential validation is a single cheap probe; keep it snappy so source creation doesn't feel hung.
VALIDATE_TIMEOUT_SECONDS = 10
# Bounds each sync request, so a gateway that accepts the connection then stalls cannot hold a
# worker open indefinitely.
SYNC_TIMEOUT_SECONDS = 120
# Time-off endpoints require an explicit window; widen it enough to capture all history and pending future requests.
TIME_OFF_WINDOW_START = "2000-01-01"
TIME_OFF_FUTURE_DAYS = 730
# The employee-table history endpoints require a `since` cursor, so a full refresh needs a floor
# old enough to predate any company's records.
EMPLOYEE_TABLE_HISTORY_START = datetime(2000, 1, 1, tzinfo=UTC)
# BambooHR's page-numbered endpoints count from zero.
FIRST_PAGE_NUMBER = 0
# Endpoint whose rows the goal-comment iterator walks to reach each goal.
GOAL_COMMENTS_PARENT = "employee_goals"
logger = structlog.get_logger(__name__)

# The employee benefits endpoint reads its filter from a GET body, and BambooHR warns that a
# gateway can strip that body. The endpoint then refuses the request with a 400.
EMPLOYEE_BENEFITS_FILTER_REJECTED = "BambooHR refused the plan filter of the employee benefits request"
EMPLOYEE_BENEFIT_PLAN_REFUSED = "BambooHR refused the enrollments of benefit plan"

# A BambooHR company subdomain is the "<company>" slug from <company>.bamboohr.com — letters, digits,
# and hyphens only. It's an editable, non-secret field spliced straight into the request path, so pin
# it to this allowlist before building any URL. Without it a value like "acme/v1/employees/123?" would
# inject extra path segments / query params and redirect the authenticated request (which carries the
# API key in its Basic auth header) at an arbitrary BambooHR endpoint.
SUBDOMAIN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")
INVALID_SUBDOMAIN_MESSAGE = (
    "Invalid BambooHR company subdomain. Use only the company name from your BambooHR URL "
    "(letters, digits, and hyphens)."
)


def _validate_subdomain(subdomain: str) -> None:
    if not SUBDOMAIN_PATTERN.fullmatch(subdomain):
        raise ValueError(f"Invalid BambooHR subdomain: {subdomain!r}")


@dataclasses.dataclass(frozen=False)
class BambooHRResumeConfig:
    next_url: str


def _base_url(subdomain: str) -> str:
    _validate_subdomain(subdomain)
    return f"{BAMBOOHR_API_HOST}/{subdomain}"


class BambooHRBasicAuth(HttpBasicAuth):
    """Basic auth where the *username* is the secret (the API key), so redact it instead of the password."""

    def secret_values(self) -> tuple[str, ...]:
        return (self.username,) if self.username else ()


def _next_url(payload: Any) -> str | None:
    """Follow BambooHR's cursor pagination if the response advertises a next page.

    Classic endpoints (directory, meta, time off) return everything in a single response with no
    ``_links``, so this yields once. Cursor-paginated endpoints expose a full URL under ``_links.next``.
    """
    if not isinstance(payload, dict):
        return None
    links = payload.get("_links")
    if links is None:
        links = payload.get("links")
    if not isinstance(links, dict):
        return None
    next_link = links.get("next")
    # Only follow pagination URLs that stay on the canonical BambooHR gateway host, so a
    # tampered or compromised API response can't point our authenticated request at an internal
    # address (SSRF) and leak the API key carried in the Basic auth header.
    if isinstance(next_link, str) and next_link.startswith(BAMBOOHR_API_HOST):
        return next_link
    return None


class BambooHRPaginator(BaseNextUrlPaginator):
    """Follows the full next-page URL BambooHR returns under ``_links.next`` (or ``links.next``),
    pinned to the gateway host via ``_next_url``."""

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        try:
            payload = response.json()
        except Exception:
            payload = None
        next_url = _next_url(payload)
        if next_url:
            self._next_url = next_url
            self._has_next_page = True
        else:
            self._has_next_page = False

    def __str__(self) -> str:
        return "BambooHRPaginator(_links.next|links.next)"


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _page_from_url(url: Any) -> int | None:
    if not isinstance(url, str):
        return None
    values = parse_qs(urlsplit(url).query).get("page")
    return _as_int(values[0]) if values else None


class BambooHRPageLinksPaginator(BasePaginator):
    """Walks a page-numbered endpoint by the page number in the next-page link of each response.

    The link is read only for the page number it carries, never followed: BambooHR builds it
    against the company's own domain while we call the same API through the gateway host the
    API key was issued for, so following it verbatim would leave that host. Reading the number
    from the link also keeps the walk correct whichever page number the endpoint counts from.
    """

    def __init__(self, page_param: str = "page") -> None:
        super().__init__()
        self.page_param = page_param
        # None until the first response tells us which page the API served by default.
        self.page: int | None = None

    def _apply(self, request: Request) -> None:
        if self.page is None:
            return
        if request.params is None:
            request.params = {}
        request.params[self.page_param] = self.page

    def init_request(self, request: Request) -> None:
        self._apply(request)

    def _next_page_url(self, payload: dict[str, Any]) -> Any:
        links = payload.get("_links")
        next_link = links.get("next") if isinstance(links, dict) else None
        return next_link.get("href") if isinstance(next_link, dict) else None

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        try:
            payload = response.json()
        except Exception:
            payload = None
        if not isinstance(payload, dict) or not data:
            self._has_next_page = False
            return
        next_page_url = self._next_page_url(payload)
        next_page = _page_from_url(next_page_url)
        if next_page is None:
            if not next_page_url:
                self._has_next_page = False
                return
            # A next link we cannot read a page number out of still means more rows, so step
            # forward rather than truncating the table. The step is always +1 on the page we
            # last asked for, so the walk cannot revisit a page it already fetched.
            next_page = (self.page or 0) + 1
        elif self.page is not None and next_page <= self.page:
            # A link that does not move forward would fetch the same pages again with no end.
            self._has_next_page = False
            return
        self.page = next_page
        self._has_next_page = True

    def update_request(self, request: Request) -> None:
        self._apply(request)

    def __str__(self) -> str:
        return "BambooHRPageLinksPaginator(_links.next.href)"


class BambooHRApplicationsPaginator(BambooHRPageLinksPaginator):
    """Walks the ATS applications envelope (``paginationComplete`` plus ``nextPageUrl``)."""

    def _next_page_url(self, payload: dict[str, Any]) -> Any:
        if payload.get("paginationComplete"):
            return None
        return payload.get("nextPageUrl")

    def __str__(self) -> str:
        return "BambooHRApplicationsPaginator(paginationComplete|nextPageUrl)"


class BambooHRNextPagePaginator(BambooHRPageLinksPaginator):
    """Walks the custom reports endpoint by the ``pagination`` object of each response.

    The endpoint clamps an out-of-range page to the last page instead of answering empty, so the
    walk must never ask past the last page. ``current_page`` and ``total_pages`` bound it; the page
    number in ``next_page`` is the fallback when they are missing.
    """

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        self._has_next_page = False
        try:
            payload = response.json()
        except Exception:
            return
        pagination = payload.get("pagination") if isinstance(payload, dict) else None
        if not data or not isinstance(pagination, dict) or not pagination.get("next_page"):
            return
        # The first request sends no page, and the endpoint then serves page 1.
        served = _as_int(pagination.get("current_page")) or self.page or 1
        if self.page is not None and served < self.page:
            return
        total_pages = _as_int(pagination.get("total_pages"))
        if total_pages is not None:
            if served >= total_pages:
                return
            next_page = served + 1
        else:
            linked_page = _page_from_url(pagination["next_page"])
            if linked_page is None or linked_page <= served:
                logger.warning("BambooHR custom reports gave no next page number", next_page=pagination["next_page"])
                return
            next_page = linked_page
        self.page = next_page
        self._has_next_page = True

    def __str__(self) -> str:
        return "BambooHRNextPagePaginator(pagination.current_page|total_pages|next_page)"


def _paginator_for(config: BambooHREndpointConfig) -> BasePaginator:
    if config.pagination == "single":
        return SinglePagePaginator()
    if config.pagination == "page_number":
        return PageNumberPaginator(base_page=FIRST_PAGE_NUMBER, stop_after_empty_page=True)
    if config.pagination == "ats_applications":
        return BambooHRApplicationsPaginator()
    if config.pagination == "page_links":
        return BambooHRPageLinksPaginator()
    if config.pagination == "next_page":
        return BambooHRNextPagePaginator()
    return BambooHRPaginator()


def _selector_for(config: BambooHREndpointConfig) -> tuple[str | None, bool]:
    """Map an endpoint's response layout to a (data_selector, data_selector_required) pair.

    - "dict" shape (e.g. ``meta/users`` — ``{"<id>": {...}}``): the ``*`` wildcard flattens the
      object to its values; not required so an empty account (empty object) is a legit 0-row page.
    - "object" shape (a by-id detail endpoint): no selector, and not required, so the single
      object body is wrapped as one row instead of failing the list check.
    - Enveloped list (``data_key``): select the key and fail loudly when it's absent (an API
      change) rather than silently syncing zero rows.
    - Bare list body: no selector; require a list so an unexpected 200 envelope fails loudly
      instead of being wrapped as a garbage row.
    """
    if config.data_shape == "dict":
        return "*", False
    if config.data_shape == "object":
        # A by-id detail body is one record; the client wraps it into a single row.
        return None, False
    if config.data_key is not None:
        return config.data_key, True
    return None, True


def _endpoint_extra(config: BambooHREndpointConfig) -> Endpoint:
    """The response-shape half of an endpoint config, for the fan-out helper's endpoint overrides."""
    data_selector, data_selector_required = _selector_for(config)
    # Parent and child are paginated separately, so each side needs its own paginator instance.
    extra: Endpoint = {"data_selector_required": data_selector_required, "paginator": _paginator_for(config)}
    if data_selector is not None:
        extra["data_selector"] = data_selector
    return extra


def _rest_client(base_url: str, api_key: str) -> RESTClient:
    return RESTClient(
        base_url=base_url,
        headers={"Accept": "application/json"},
        auth=BambooHRBasicAuth(username=api_key, password=BAMBOOHR_BASIC_AUTH_PASSWORD),
        # Default for the streams this client drives directly; callers that need an endpoint's
        # own paginator pass one to `paginate`.
        paginator=SinglePagePaginator(),
        # Pins every request to the gateway host the API key was issued for.
        allowed_hosts=[],
        request_timeout=SYNC_TIMEOUT_SECONDS,
    )


def _encode_parent_id(field: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def encode(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, ENCODED_PARENT_ID: quote(str(row[field]), safe="")}

    return encode


def _training_type_row(row: dict[str, Any]) -> dict[str, Any]:
    # A type with no category carries an empty array instead of null, which would give the
    # column two types.
    if isinstance(row.get("category"), dict):
        return row
    return {**row, "category": None}


def _deduction_type_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Give each grouped sub-type a row of its own, pointing at its direct parent.

    Grouped parent ids are string slugs and leaf ids are integers, so every id is kept as a string.
    """
    rows: list[dict[str, Any]] = []
    pending: list[tuple[Any, str | None]] = [(row, None)]
    while pending:
        item, parent_id = pending.pop()
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        item_id = str(item["id"])
        rows.append({**{k: v for k, v in item.items() if k != "subTypes"}, "id": item_id, "parentId": parent_id})
        pending.extend((sub_type, item_id) for sub_type in reversed(item.get("subTypes") or []))
    return rows


ROW_MAPS: dict[str, Callable[[dict[str, Any]], dict[str, Any] | list[dict[str, Any]]]] = {
    "training_types": _training_type_row,
    "benefit_deduction_types": _deduction_type_rows,
}


def _employee_table_rows(body: Any) -> Iterator[dict[str, Any]]:
    """Flatten one ``employees/changed/tables/{table}`` response into rows.

    The response groups rows under a map of employee id — ``{"employees": {"123": {"lastChanged":
    ..., "rows": [...]}}}`` — so the employee id and the change timestamp exist only on the map
    entry. Both are stamped onto every row; the map key wins over any ``employeeId`` in the row
    because it is what the API keyed the group by.
    """
    employees = body.get("employees") if isinstance(body, dict) else None
    if not isinstance(employees, dict):
        raise ValueError(
            "Required an 'employees' object in the response body, got "
            f"{type(employees).__name__}. The API response shape may have changed."
        )
    for employee_id, entry in employees.items():
        if not isinstance(entry, dict):
            continue
        last_changed = entry.get(EMPLOYEE_TABLE_LAST_CHANGED)
        for row in entry.get("rows") or []:
            yield {
                **row,
                EMPLOYEE_TABLE_EMPLOYEE_ID: str(employee_id),
                EMPLOYEE_TABLE_LAST_CHANGED: last_changed,
            }


def _employee_table_pages(
    client: RESTClient, config: BambooHREndpointConfig, since: datetime
) -> Iterator[list[dict[str, Any]]]:
    for page in client.paginate(path=config.path, params={"since": since.isoformat()}):
        for body in page:
            rows = list(_employee_table_rows(body))
            # Rows arrive grouped by employee, in no order — sort so the cursor really is
            # ascending and the pipeline's watermark can only move forward over rows we yielded.
            rows.sort(key=_last_changed_sort_key)
            if rows:
                yield rows


def _last_changed_sort_key(row: dict[str, Any]) -> datetime:
    return parse_datetime_value(row.get(EMPLOYEE_TABLE_LAST_CHANGED)) or datetime.min.replace(tzinfo=UTC)


def _chunked_window_pages(
    client: RESTClient, config: BambooHREndpointConfig, window: ChunkedDateWindow
) -> Iterator[list[dict[str, Any]]]:
    today = datetime.now(UTC).date()
    start = today - timedelta(days=window.history_days)
    while start <= today:
        end = min(start + timedelta(days=window.chunk_days - 1), today)
        yield from _window_pages(client, config, start, end)
        start = end + timedelta(days=1)


def _window_pages(
    client: RESTClient, config: BambooHREndpointConfig, start: date, end: date
) -> Iterator[list[dict[str, Any]]]:
    params = {"start": start.isoformat(), "end": end.isoformat()}
    for page in client.paginate(path=config.path, params=params, data_selector_required=True):
        if page:
            yield page


def _format_path(path: str, **values: Any) -> str:
    """Bind path placeholders to ids taken from an API response.

    The ids are percent-encoded because they land in the request path: an id carrying a ``/`` or
    a ``?`` would otherwise add path segments or query params to an authenticated request.
    """
    for key, value in values.items():
        path = path.replace("{" + key + "}", quote(str(value), safe=""))
    return path


def _rows_for(
    client: RESTClient, config: BambooHREndpointConfig, path: str | None = None, params: dict[str, Any] | None = None
) -> Iterator[dict[str, Any]]:
    data_selector, data_selector_required = _selector_for(config)
    for page in client.paginate(
        path=path or config.path,
        params=config.params if params is None else params,
        paginator=_paginator_for(config),
        data_selector=data_selector,
        data_selector_required=data_selector_required,
    ):
        yield from page


def _param_variant_pages(client: RESTClient, config: BambooHREndpointConfig) -> Iterator[list[dict[str, Any]]]:
    """Walk an endpoint once per param variant, because no single request reaches every row."""
    for variant in config.param_variants:
        for page in client.paginate(
            path=config.path,
            params={**config.params, **variant},
            paginator=_paginator_for(config),
            data_selector=_selector_for(config)[0],
            data_selector_required=_selector_for(config)[1],
        ):
            if page:
                yield page


def _goal_comment_pages(client: RESTClient, config: BambooHREndpointConfig) -> Iterator[list[dict[str, Any]]]:
    """Walk the directory, then each employee's goals, then each goal's comments.

    Two fan-out levels deep, which the single-hop dependent-resource helper cannot express. A
    comment row names neither the goal nor the employee it belongs to, so both are stamped on.
    """
    goals_config = BAMBOOHR_ENDPOINTS[GOAL_COMMENTS_PARENT]
    goals_fanout = goals_config.fanout
    if goals_fanout is None:
        raise ValueError(f"'{GOAL_COMMENTS_PARENT}' must fan out over a parent endpoint")
    employees_config = BAMBOOHR_ENDPOINTS[goals_fanout.parent_name]

    for employee in _rows_for(client, employees_config):
        employee_id = employee.get(goals_fanout.resolve_field)
        if employee_id is None:
            continue
        goals_path = _format_path(goals_config.path, employeeId=employee_id)
        for goal in _rows_for(client, goals_config, path=goals_path, params=dict(goals_fanout.child_params)):
            goal_id = goal.get("id")
            if goal_id is None:
                continue
            path = _format_path(config.path, employeeId=employee_id, goalId=goal_id)
            rows = [
                {**row, EMPLOYEE_TABLE_EMPLOYEE_ID: str(employee_id), GOAL_ID: str(goal_id)}
                for row in _rows_for(client, config, path=path)
            ]
            if rows:
                yield rows


def _employee_benefit_rows(group: Any) -> Iterator[dict[str, Any]]:
    """Flatten one ``employeeBenefits`` entry into a row per enrollment record.

    The employee id and pay frequency exist only on the group, so both are stamped onto each record.
    """
    if not isinstance(group, dict) or group.get("employeeId") is None:
        return
    employee_id = str(group["employeeId"])
    for record in group.get("employeeBenefit") or []:
        if isinstance(record, dict):
            yield {**record, EMPLOYEE_TABLE_EMPLOYEE_ID: employee_id, "payFrequency": group.get("payFrequency")}


def _employee_benefit_pages(client: RESTClient, config: BambooHREndpointConfig) -> Iterator[list[dict[str, Any]]]:
    """Ask for the enrollments of each company benefit plan in turn.

    The endpoint refuses a request with no filter, and filters only by employee, plan or effective
    date. There are far fewer plans than employees, so one request per plan is the cheapest walk.
    """
    # A 400 on every plan means the gateway dropped the filter body. A 400 on some plans only is
    # about those plans, and it fails the sync: a full refresh without them would delete their rows.
    filter_accepted = False
    refused: list[tuple[int, HTTPError]] = []
    for benefit in _rows_for(client, BAMBOOHR_ENDPOINTS[COMPANY_BENEFITS]):
        company_benefit_id = _as_int(benefit.get("id"))
        if company_benefit_id is None:
            continue
        rows: list[dict[str, Any]] = []
        try:
            for page in client.paginate(
                path=config.path,
                # The filter goes in a JSON body even though the method is GET.
                json={"filters": {"companyBenefitId": company_benefit_id}},
                paginator=SinglePagePaginator(),
                data_selector=config.data_key,
                data_selector_required=True,
            ):
                for group in page:
                    rows.extend(_employee_benefit_rows(group))
        except HTTPError as err:
            if err.response is None or err.response.status_code != 400:
                raise
            refused.append((company_benefit_id, err))
        else:
            filter_accepted = True
        if filter_accepted and refused:
            plan_id, refusal = refused[0]
            raise ValueError(f"{EMPLOYEE_BENEFIT_PLAN_REFUSED} {plan_id}: {refusal}") from refusal
        if rows:
            yield rows
        else:
            # Nothing is buffered between plans, so a plan with no enrollments is a safe point.
            reach_safe_point()
    if refused:
        _, refusal = refused[0]
        raise ValueError(f"{EMPLOYEE_BENEFITS_FILTER_REJECTED}: {refusal}") from refusal


def _employee_table_since(should_use_incremental_field: bool, db_incremental_field_last_value: Any) -> datetime:
    if not should_use_incremental_field:
        return EMPLOYEE_TABLE_HISTORY_START
    return parse_datetime_value(db_incremental_field_last_value) or EMPLOYEE_TABLE_HISTORY_START


def bamboohr_source(
    subdomain: str,
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[BambooHRResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> SourceResponse:
    config = BAMBOOHR_ENDPOINTS[endpoint]
    base_url = _base_url(subdomain)

    if config.param_variants:
        client = _rest_client(base_url, api_key)
        return SourceResponse(
            name=endpoint,
            items=lambda: _param_variant_pages(client, config),
            primary_keys=config.primary_keys,
        )

    if config.custom_iterator == "goal_comments":
        client = _rest_client(base_url, api_key)
        return SourceResponse(
            name=endpoint,
            items=lambda: _goal_comment_pages(client, config),
            primary_keys=config.primary_keys,
        )

    if config.custom_iterator == "employee_benefits":
        client = _rest_client(base_url, api_key)
        return SourceResponse(
            name=endpoint,
            items=lambda: _employee_benefit_pages(client, config),
            primary_keys=config.primary_keys,
        )

    if config.employee_table is not None:
        client = _rest_client(base_url, api_key)
        since = _employee_table_since(should_use_incremental_field, db_incremental_field_last_value)
        return SourceResponse(
            name=endpoint,
            items=lambda: _employee_table_pages(client, config, since),
            primary_keys=config.primary_keys,
        )

    if config.chunked_date_window is not None:
        client = _rest_client(base_url, api_key)
        window = config.chunked_date_window
        return SourceResponse(
            name=endpoint,
            items=lambda: _chunked_window_pages(client, config, window),
            primary_keys=config.primary_keys,
        )

    client_config: ClientConfig = {
        "base_url": base_url,
        "headers": {"Accept": "application/json"},
        # Auth goes through the framework config so the API key is redacted from logs;
        # only the non-secret Accept header is set on the session.
        "auth": BambooHRBasicAuth(username=api_key, password=BAMBOOHR_BASIC_AUTH_PASSWORD),
        "paginator": _paginator_for(config),
    }

    if config.fanout is not None:
        parent_config = BAMBOOHR_ENDPOINTS[config.fanout.parent_name]
        resource = cast(
            Iterable[Any],
            build_dependent_resource(
                endpoint_configs=BAMBOOHR_ENDPOINTS,
                child_endpoint=endpoint,
                fanout=config.fanout,
                client_config=client_config,
                path_format_values={},
                team_id=team_id,
                job_id=job_id,
                db_incremental_field_last_value=None,
                # BambooHR list endpoints take no page-size parameter.
                page_size_param=None,
                parent_endpoint_extra=_endpoint_extra(parent_config),
                child_endpoint_extra=_endpoint_extra(config),
                parent_data_map=(_encode_parent_id(config.encode_parent_field) if config.encode_parent_field else None),
            ),
        )
        return SourceResponse(
            name=endpoint,
            items=lambda: resource,
            primary_keys=config.primary_keys,
        )

    params: dict[str, Any] = dict(config.params)
    if config.requires_date_window:
        params["start"] = TIME_OFF_WINDOW_START
        params["end"] = (datetime.now(UTC) + timedelta(days=TIME_OFF_FUTURE_DAYS)).strftime("%Y-%m-%d")

    data_selector, data_selector_required = _selector_for(config)

    rest_config: RESTAPIConfig = {
        "client": client_config,
        "resources": [
            {
                "name": endpoint,
                "endpoint": {
                    "path": config.path,
                    "params": params,
                    "data_selector": data_selector,
                    "data_selector_required": data_selector_required,
                },
                "data_map": ROW_MAPS.get(endpoint),
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            # Guard the persisted resume URL too — only ever saved from _next_url (host-pinned),
            # but re-check so a tampered Redis state can't redirect our authenticated request.
            if not resume.next_url.startswith(BAMBOOHR_API_HOST):
                raise ValueError(f"BambooHR resume state contains an unexpected URL: {resume.next_url!r}")
            initial_paginator_state = {"next_url": resume.next_url}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only while a next page remains; the hook fires AFTER a page is yielded so a
        # crash re-yields the last page (merge dedupes on PK) rather than skipping it.
        if state and state.get("next_url"):
            resumable_source_manager.save_state(BambooHRResumeConfig(next_url=state["next_url"]))

    resource = rest_api_resource(
        rest_config,
        team_id,
        job_id,
        None,  # every BambooHR stream is full-refresh (see settings.py)
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=config.primary_keys,
    )


def validate_credentials(subdomain: str, api_key: str, schema_name: Optional[str] = None) -> tuple[bool, str | None]:
    """Cheap probe against ``meta/fields`` to confirm the subdomain + API key are genuine.

    A 403 means the key is valid but lacks scope for this endpoint — accept it at source-create
    (``schema_name is None``) since users may only grant the scopes they intend to sync.
    """
    try:
        url = f"{_base_url(subdomain)}/v1/meta/fields"
    except ValueError:
        return False, INVALID_SUBDOMAIN_MESSAGE

    ok, status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(api_key,)),
        url,
        headers={"Accept": "application/json"},
        auth=BambooHRBasicAuth(username=api_key, password=BAMBOOHR_BASIC_AUTH_PASSWORD),
        timeout=VALIDATE_TIMEOUT_SECONDS,
    )

    if ok:
        return True, None
    if status is None:
        return False, "Could not connect to BambooHR. Check the company subdomain and try again."
    if status == 401:
        return False, "Invalid BambooHR API key."
    if status == 404:
        return False, "BambooHR company subdomain not found. Use the subdomain from your BambooHR URL."
    if status == 403:
        if schema_name is None:
            return True, None
        return False, "Your BambooHR API key does not have permission to access this data."
    return False, f"BambooHR API returned an unexpected status code: {status}"
