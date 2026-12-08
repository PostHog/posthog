import re
import copy
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any, Optional
from urllib.parse import SplitResult, quote, unquote, urlsplit

import requests
import structlog
from requests import Request, Response

from products.warehouse_sources.sources.grafana_irm.settings import (
    GRAFANA_IRM_ENDPOINTS,
    INCIDENT_PAGE_SIZE,
    ONCALL_PAGE_SIZE,
    GrafanaIRMEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    BearerTokenAuth,
    ClientConfig,
    Endpoint,
    EndpointResource,
    PageNumberPaginator,
    RESTAPIConfig,
    RESTClient,
    ResumableSourceManager,
    SinglePagePaginator,
    SourceResponse,
    build_dependent_resource,
    make_tracked_session,
    reach_safe_point,
    rest_api_resource,
)

# Grafana IRM is a Grafana Cloud product: both the stack and the OnCall API live under this domain.
# Pinning to it keeps the token from being sent to any host outside Grafana Cloud.
GRAFANA_CLOUD_DOMAIN = "grafana.net"
# Plain DNS labels only: urlsplit keeps characters like `\` or `%` in the hostname, and requests then
# resolves a different host than the one checked here.
_GRAFANA_CLOUD_HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+" + re.escape(GRAFANA_CLOUD_DOMAIN))
INCIDENT_API_PATH = "/api/plugins/grafana-irm-app/resources/api/v1"
REQUEST_TIMEOUT_SECONDS = 60
_KEY_UPDATES_MAX_PAGES_PER_INCIDENT = 1000
_FINAL_SHIFTS_MAX_PAGES_PER_SCHEDULE = 1000

logger = structlog.get_logger(__name__)


class GrafanaIRMConfigError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class GrafanaIRMResumeConfig:
    page: Optional[int] = None
    cursor: Optional[str] = None
    schedule_window_end: str | None = None
    schedule_fanout_state: dict[str, Any] | None = None
    incident_parent_cursor: str | None = None
    completed_incidents: list[str] = dataclasses.field(default_factory=list)
    incident_id: str | None = None
    incident_child_state: dict[str, Any] | None = None


def _parse_grafana_cloud_url(url: str, label: str) -> SplitResult:
    """Return the URL as bare ``https://<host><path>``, or raise ``GrafanaIRMConfigError``."""
    value = url.strip()
    if "://" not in value:
        value = f"https://{value}"
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise GrafanaIRMConfigError(f"The {label} is not a valid URL.")
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password or port not in (None, 443):
        raise GrafanaIRMConfigError(f"The {label} must be a plain https:// URL.")
    if not _GRAFANA_CLOUD_HOSTNAME.fullmatch(hostname):
        raise GrafanaIRMConfigError(f"The {label} must be a Grafana Cloud URL ending in .{GRAFANA_CLOUD_DOMAIN}.")
    return SplitResult(scheme="https", netloc=hostname, path=parsed.path.rstrip("/"), query="", fragment="")


def normalize_stack_url(url: str) -> str:
    """``yourstack.grafana.net/a/grafana-irm-app`` -> ``https://yourstack.grafana.net``."""
    return _parse_grafana_cloud_url(url, "Grafana stack URL")._replace(path="").geturl()


def normalize_oncall_api_url(url: str) -> str:
    """Keep the path (``https://oncall-prod-us-central-0.grafana.net/oncall``) but drop a pasted ``/api/v1`` suffix."""
    parsed = _parse_grafana_cloud_url(url, "OnCall API URL")
    return parsed._replace(path=parsed.path.removesuffix("/api/v1")).geturl()


class IncidentCursorPaginator(BasePaginator):
    """Cursor pagination for the Incident RPC API.

    The cursor travels inside the POST body as ``{"nextValue": ..., "hasMore": ...}`` and the
    response echoes the next one, which the built-in cursor paginator can't express.
    """

    def __init__(self) -> None:
        super().__init__()
        self._next_value: Optional[str] = None

    def _apply(self, request: Request) -> None:
        if self._next_value is not None:
            # Copy so the endpoint's shared body template never carries a cursor into another request.
            request.json = {**(request.json or {}), "cursor": {"nextValue": self._next_value, "hasMore": True}}

    def init_request(self, request: Request) -> None:
        self._apply(request)

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        try:
            cursor = response.json().get("cursor") or {}
        except Exception:
            cursor = {}
        next_value = cursor.get("nextValue")
        if cursor.get("hasMore") and next_value:
            self._next_value = next_value
            self._has_next_page = True
        else:
            self._has_next_page = False

    def update_request(self, request: Request) -> None:
        self._apply(request)

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        return {"cursor": self._next_value} if self._has_next_page and self._next_value is not None else None

    def set_resume_state(self, state: dict[str, Any]) -> None:
        cursor = state.get("cursor")
        if cursor:
            self._next_value = str(cursor)
            self._has_next_page = True


class KeyUpdatesCursorPaginator(IncidentCursorPaginator):
    def __init__(self, incident_id: str) -> None:
        super().__init__()
        self._incident_id = incident_id
        self._pages = 0

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        super().update_state(response, data)
        self._pages += 1
        if self._pages >= _KEY_UPDATES_MAX_PAGES_PER_INCIDENT and self.has_next_page:
            logger.warning(
                "grafana_irm.page_cap_reached",
                resource="incident_key_updates",
                incident_id=self._incident_id,
                pages=self._pages,
            )
            raise RuntimeError(
                f"Grafana IRM key updates have more pages after the per-incident limit of "
                f"{_KEY_UPDATES_MAX_PAGES_PER_INCIDENT}."
            )

    def get_resume_state(self) -> dict[str, Any] | None:
        state = super().get_resume_state()
        if state is not None:
            state["pages"] = self._pages
        return state

    def set_resume_state(self, state: dict[str, Any]) -> None:
        super().set_resume_state(state)
        self._pages = state.get("pages", 0)


class FinalShiftsPaginator(PageNumberPaginator):
    def __init__(self) -> None:
        super().__init__(base_page=1, page_param="page", total_path="total_pages")

    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        super().update_state(response, data)
        if self.has_next_page and self.page > _FINAL_SHIFTS_MAX_PAGES_PER_SCHEDULE:
            schedule_id = unquote(urlsplit(response.url).path.rstrip("/").rsplit("/", 2)[-2])
            logger.warning(
                "grafana_irm.page_cap_reached",
                resource="final_schedule_shifts",
                schedule_id=schedule_id,
                pages=self.page - 1,
            )
            raise RuntimeError(
                f"Grafana IRM final schedule shifts have more pages after the per-schedule limit of "
                f"{_FINAL_SHIFTS_MAX_PAGES_PER_SCHEDULE}."
            )


def _oncall_paginator() -> PageNumberPaginator:
    # A page past the end returns the last page again instead of an empty one, so `total_pages` is
    # the only reliable stop signal.
    return PageNumberPaginator(base_page=1, page_param="page", total_path="total_pages")


def _base_url(config: GrafanaIRMEndpointConfig, stack_url: str, oncall_api_url: str) -> str:
    return oncall_api_url if config.api == "oncall" else f"{stack_url}{INCIDENT_API_PATH}"


def _headers(config: GrafanaIRMEndpointConfig, stack_url: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if config.api == "oncall":
        # With a service account token, OnCall resolves the stack from this header.
        headers["X-Grafana-URL"] = stack_url
    return headers


def _drop_fields(fields: tuple[str, ...]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def drop(row: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in row.items() if key not in fields}

    return drop


def _client_config(config: GrafanaIRMEndpointConfig, token: str, stack_url: str, oncall_api_url: str) -> ClientConfig:
    return {
        "base_url": _base_url(config, stack_url, oncall_api_url),
        "headers": _headers(config, stack_url),
        "auth": {"type": "bearer", "token": token},
        "paginator": _oncall_paginator() if config.api == "oncall" else IncidentCursorPaginator(),
        "allowed_hosts": [],
        "allow_redirects": False,
        "request_timeout": REQUEST_TIMEOUT_SECONDS,
    }


def _resource_config(
    config: GrafanaIRMEndpointConfig, token: str, stack_url: str, oncall_api_url: str
) -> RESTAPIConfig:
    endpoint: Endpoint = {
        "path": config.path,
        "data_selector": config.data_selector,
        "data_selector_required": True,
    }
    if config.api == "oncall":
        endpoint["method"] = "get"
        endpoint["params"] = {**config.params, "perpage": ONCALL_PAGE_SIZE}
    else:
        endpoint["method"] = "post"
        endpoint["json"] = copy.deepcopy(config.json)

    resource: EndpointResource = {
        "name": config.name,
        "table_name": config.name,
        "write_disposition": "replace",
        "endpoint": endpoint,
        "table_format": "delta",
    }
    if config.dropped_fields:
        resource["data_map"] = _drop_fields(config.dropped_fields)

    return {
        "client": _client_config(config, token, stack_url, oncall_api_url),
        "resources": [resource],
    }


def _incident_client(token: str, stack_url: str) -> RESTClient:
    return RESTClient(
        base_url=f"{stack_url}{INCIDENT_API_PATH}",
        headers={"Accept": "application/json"},
        auth=BearerTokenAuth(token),
        allowed_hosts=[],
        allow_redirects=False,
        request_timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _oncall_client(token: str, stack_url: str, oncall_api_url: str) -> RESTClient:
    return RESTClient(
        base_url=oncall_api_url,
        headers={"Accept": "application/json", "X-Grafana-URL": stack_url},
        auth=BearerTokenAuth(token),
        allowed_hosts=[],
        allow_redirects=False,
        request_timeout=REQUEST_TIMEOUT_SECONDS,
    )


def _alert_pages(client: RESTClient) -> Iterator[list[dict[str, Any]]]:
    """Fan out over every alert group and yield its alerts page by page.

    The alerts list rejects requests without an ``alert_group_id`` filter, which the declarative
    fan-out can only bind into the URL path.
    """
    alert_groups = GRAFANA_IRM_ENDPOINTS["alert_groups"]
    alerts = GRAFANA_IRM_ENDPOINTS["alerts"]

    for alert_group_page in client.paginate(
        alert_groups.path,
        params={"perpage": ONCALL_PAGE_SIZE},
        paginator=_oncall_paginator(),
        data_selector=alert_groups.data_selector,
        data_selector_required=True,
    ):
        for alert_group in alert_group_page:
            alert_group_id = alert_group.get("id")
            if not alert_group_id:
                continue
            found = False
            for alert_page in client.paginate(
                alerts.path,
                params={"perpage": ONCALL_PAGE_SIZE, "alert_group_id": alert_group_id},
                paginator=_oncall_paginator(),
                data_selector=alerts.data_selector,
                data_selector_required=True,
            ):
                if alert_page:
                    found = True
                    yield alert_page
            if not found:
                reach_safe_point()


def _incident_membership_pages(client: RESTClient) -> Iterator[list[dict[str, Any]]]:
    """Fan out over every incident and yield the full list of people involved in it.

    Assignments carry no incident ID and nest the user, so both IDs are lifted onto each row to
    form the primary key.
    """
    incidents = GRAFANA_IRM_ENDPOINTS["incidents"]
    membership = GRAFANA_IRM_ENDPOINTS["incident_membership"]
    incident_query = {"query": {"limit": INCIDENT_PAGE_SIZE, "orderField": "createdTime", "orderDirection": "ASC"}}

    for incident_page in client.paginate(
        incidents.path,
        method="post",
        json=incident_query,
        paginator=IncidentCursorPaginator(),
        data_selector=incidents.data_selector,
        data_selector_required=True,
    ):
        for incident in incident_page:
            incident_id = incident.get("incidentID")
            if not incident_id:
                continue
            rows: list[dict[str, Any]] = []
            for assignment_page in client.paginate(
                membership.path,
                method="post",
                json={"incidentID": incident_id},
                paginator=SinglePagePaginator(),
                data_selector=membership.data_selector,
                data_selector_required=True,
                data_selector_empty_ok=True,
            ):
                for assignment in assignment_page:
                    user_id = (assignment.get("user") or {}).get("userID")
                    # An assignment without a user would have a null primary key.
                    if user_id:
                        rows.append({**assignment, "incidentID": incident_id, "userID": user_id})
            if rows:
                yield rows
            else:
                reach_safe_point()


def _encode_schedule_id(schedule: dict[str, Any]) -> dict[str, Any] | list[dict[str, Any]]:
    schedule_id = schedule.get("id")
    if not schedule_id:
        return []
    return {**schedule, "encoded_schedule_id": quote(schedule_id, safe="")}


def _incident_child_pages(
    client: RESTClient,
    child: GrafanaIRMEndpointConfig,
    resume_manager: ResumableSourceManager[GrafanaIRMResumeConfig] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """The declarative fan-out cannot bind the parent ID into the POST body."""

    incidents = GRAFANA_IRM_ENDPOINTS["incidents"]
    incident_query = {"query": {"limit": INCIDENT_PAGE_SIZE, "orderField": "createdTime", "orderDirection": "ASC"}}
    resume = resume_manager.load_state() if resume_manager is not None else None
    parent_cursor = resume.incident_parent_cursor if resume else None
    completed = set(resume.completed_incidents) if resume else set()
    next_parent_cursor: str | None = None
    pending_parent_cursor: str | None = None

    def track_parent(state: dict[str, Any] | None, has_next_page: bool) -> None:
        nonlocal next_parent_cursor
        next_parent_cursor = state.get("cursor") if state and has_next_page else None

    def checkpoint_child(state: dict[str, Any] | None, has_next_page: bool, *, incident_id: str) -> None:
        assert resume_manager is not None
        if not has_next_page:
            completed.add(incident_id)
        resume_manager.save_state(
            GrafanaIRMResumeConfig(
                incident_parent_cursor=parent_cursor,
                completed_incidents=sorted(completed),
                incident_id=incident_id if has_next_page else None,
                incident_child_state=state,
            )
        )

    for incident_page in client.paginate(
        incidents.path,
        method="post",
        json=incident_query,
        paginator=IncidentCursorPaginator(),
        data_selector=incidents.data_selector,
        data_selector_required=True,
        initial_paginator_state={"cursor": parent_cursor} if parent_cursor else None,
        page_state_hook=track_parent if resume_manager is not None else None,
    ):
        # Stage the parent advance before this page's first yield, so the pipeline commits it with that batch.
        if resume_manager is not None and pending_parent_cursor is not None:
            parent_cursor = pending_parent_cursor
            pending_parent_cursor = None
            completed.clear()
            resume = None
            resume_manager.save_state(GrafanaIRMResumeConfig(incident_parent_cursor=parent_cursor))
            reach_safe_point()
        for incident in incident_page:
            incident_id = incident.get("incidentID")
            if not incident_id or incident_id in completed:
                continue
            body = copy.deepcopy(child.json)
            body["query"]["incidentID"] = incident_id
            child_state = resume.incident_child_state if resume and resume.incident_id == incident_id else None
            for child_page in client.paginate(
                child.path,
                method="post",
                json=body,
                paginator=KeyUpdatesCursorPaginator(incident_id)
                if child.name == "incident_key_updates"
                else IncidentCursorPaginator(),
                data_selector=child.data_selector,
                data_selector_required=True,
                data_selector_empty_ok=True,
                initial_paginator_state=child_state,
                page_state_hook=partial(checkpoint_child, incident_id=incident_id)
                if resume_manager is not None
                else None,
            ):
                if child_page:
                    yield child_page
                else:
                    reach_safe_point()
        pending_parent_cursor = next_parent_cursor
        reach_safe_point()


def _final_schedule_shifts(
    config: GrafanaIRMEndpointConfig,
    client_config: ClientConfig,
    team_id: int,
    job_id: str,
    resume_manager: ResumableSourceManager[GrafanaIRMResumeConfig],
) -> SourceResponse:
    assert config.fanout is not None
    resume = resume_manager.load_state() or GrafanaIRMResumeConfig()
    end_date = resume.schedule_window_end or datetime.now(UTC).date().isoformat()
    start_date = (date.fromisoformat(end_date) - timedelta(days=365)).isoformat()

    def save_checkpoint(state: dict[str, Any] | None) -> None:
        resume_manager.save_state(GrafanaIRMResumeConfig(schedule_window_end=end_date, schedule_fanout_state=state))

    parent = GRAFANA_IRM_ENDPOINTS[config.fanout.parent_name]
    resource = build_dependent_resource(
        endpoint_configs=GRAFANA_IRM_ENDPOINTS,
        child_endpoint=config.name,
        fanout=config.fanout,
        client_config=client_config,
        path_format_values={},
        team_id=team_id,
        job_id=job_id,
        db_incremental_field_last_value=None,
        page_size_param="perpage",
        parent_data_map=_encode_schedule_id,
        parent_endpoint_extra={"data_selector": parent.data_selector, "data_selector_required": True},
        child_endpoint_extra={
            "data_selector": config.data_selector,
            "data_selector_required": True,
            "paginator": FinalShiftsPaginator(),
        },
        child_params_extra={"start_date": start_date, "end_date": end_date},
        resume_hook=save_checkpoint,
        initial_paginator_state=resume.schedule_fanout_state,
        resume_parent_pagination=True,
    )
    return SourceResponse(name=config.name, items=lambda: resource, primary_keys=list(config.primary_keys))


def grafana_irm_source(
    token: str,
    stack_url: str,
    oncall_api_url: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[GrafanaIRMResumeConfig],
) -> SourceResponse:
    config = GRAFANA_IRM_ENDPOINTS[endpoint]
    stack_url = normalize_stack_url(stack_url)
    oncall_api_url = normalize_oncall_api_url(oncall_api_url)

    if config.fanout is not None:
        return _final_schedule_shifts(
            config, _client_config(config, token, stack_url, oncall_api_url), team_id, job_id, resumable_source_manager
        )

    partition_kwargs: dict[str, Any] = {}
    if config.partition_key:
        partition_kwargs = {
            "partition_count": 1,
            "partition_size": 1,
            "partition_mode": "datetime",
            "partition_format": "week",
            "partition_keys": [config.partition_key],
        }

    fan_out_pages: dict[str, Callable[[], Iterator[list[dict[str, Any]]]]] = {
        "incident_activity": lambda: _incident_child_pages(_incident_client(token, stack_url), config),
        "incident_key_updates": lambda: _incident_child_pages(
            _incident_client(token, stack_url), config, resumable_source_manager
        ),
        "incident_membership": lambda: _incident_membership_pages(_incident_client(token, stack_url)),
        "alerts": lambda: _alert_pages(_oncall_client(token, stack_url, oncall_api_url)),
    }
    if endpoint in fan_out_pages:
        return SourceResponse(
            name=endpoint,
            items=fan_out_pages[endpoint],
            primary_keys=list(config.primary_keys),
            **partition_kwargs,
        )

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            state = {"page": resume.page, "cursor": resume.cursor}
            initial_paginator_state = {key: value for key, value in state.items() if value is not None} or None

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        if not state:
            return
        if state.get("page") is not None:
            resumable_source_manager.save_state(GrafanaIRMResumeConfig(page=int(state["page"])))
        elif state.get("cursor"):
            resumable_source_manager.save_state(GrafanaIRMResumeConfig(cursor=str(state["cursor"])))

    resource = rest_api_resource(
        _resource_config(config, token, stack_url, oncall_api_url),
        team_id,
        job_id,
        None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=list(config.primary_keys),
        **partition_kwargs,
    )


def _probe(session: requests.Session, method: str, url: str, **kwargs: Any) -> Optional[int]:
    # Only the status matters, so stream and never read the body.
    try:
        with session.request(method, url, timeout=10, allow_redirects=False, stream=True, **kwargs) as response:
            return response.status_code
    except requests.exceptions.RequestException:
        return None


def validate_credentials(
    token: str, stack_url: str, oncall_api_url: str, schema_name: Optional[str] = None
) -> tuple[bool, str | None]:
    """Probe both IRM APIs with one cheap request each.

    A 403 means the token is genuine but lacks a permission. Accept it at source creation, since the
    user may only sync some tables, and fail only when a specific table is being checked.
    """
    try:
        stack_url = normalize_stack_url(stack_url)
        oncall_api_url = normalize_oncall_api_url(oncall_api_url)
    except GrafanaIRMConfigError as e:
        return False, str(e)

    config = GRAFANA_IRM_ENDPOINTS.get(schema_name) if schema_name else None
    probe_oncall = config is None or config.api == "oncall"
    probe_incident = config is None or config.api == "incident"
    session = make_tracked_session(redact_values=(token,))
    auth_header = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    if probe_oncall:
        # A fan-out child needs a parent ID, so probe its parent, which takes the same permission.
        probe_name = config.probe_name if config is not None else "alert_groups"
        oncall_path = GRAFANA_IRM_ENDPOINTS[probe_name].path
        status = _probe(
            session,
            "GET",
            f"{oncall_api_url}{oncall_path}",
            params={"perpage": 1},
            headers={**auth_header, "X-Grafana-URL": stack_url},
        )
        if status is None:
            return False, "Couldn't reach the OnCall API. Check the OnCall API URL."
        if status == 401:
            return False, "Grafana rejected the token. Check the service account token and the Grafana stack URL."
        if status == 403 and config is not None:
            return False, "Your service account token doesn't have permission to read this table."
        if status == 404:
            return (
                False,
                "The OnCall API URL doesn't point to an OnCall API. Copy it from IRM > Settings > Admin & API.",
            )
        if status not in (200, 403):
            return False, f"The OnCall API returned an unexpected response (HTTP {status})."

    if probe_incident:
        status = _probe(
            session,
            "POST",
            f"{stack_url}{INCIDENT_API_PATH}{GRAFANA_IRM_ENDPOINTS['incidents'].path}",
            json={"query": {"limit": 1}},
            headers=auth_header,
        )
        if status is None:
            return False, "Couldn't reach your Grafana stack. Check the Grafana stack URL."
        if status == 401:
            return False, "Grafana rejected the token. Check the service account token and the Grafana stack URL."
        if status == 403 and config is not None:
            return False, "Your service account token doesn't have permission to read incidents."
        if status == 404:
            return False, "Grafana IRM isn't enabled on this Grafana stack."
        if status not in (200, 403):
            return False, f"The Grafana Incident API returned an unexpected response (HTTP {status})."

    return True, None
