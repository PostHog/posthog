from collections.abc import Iterator
from typing import Any, Optional

import requests
from requests.auth import HTTPBasicAuth

from products.warehouse_sources.sources.pleo.settings import (
    ACCOUNTING_ENTRIES,
    BASE_URL,
    COMPANIES,
    PAGE_SIZE,
    PLEO_ENDPOINTS,
    PleoEndpoint,
)
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    format_datetime,
    frozen,
    make_tracked_session,
    parse_datetime_or_epoch,
    raise_for_retryable_status,
    raise_for_status_redacted,
)

REQUEST_TIMEOUT = (10.0, 60.0)
VALIDATE_TIMEOUT = 20.0
VENDOR = "Pleo"


@frozen
class PleoResumeConfig:
    company_id: Optional[str] = None
    after: Optional[str] = None
    performed_at_start: Optional[str] = None


class PleoClient:
    def __init__(self, api_key: str) -> None:
        self._auth = HTTPBasicAuth(api_key.strip(), "")
        self._session = make_tracked_session(redact_values=(api_key.strip(),))

    def request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
        timeout: Any = REQUEST_TIMEOUT,
    ) -> requests.Response:
        return self._session.request(
            method, f"{BASE_URL}{path}", params=params, json=body, auth=self._auth, timeout=timeout
        )

    def fetch(
        self, method: str, path: str, params: dict[str, Any], body: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        response = self.request(method, path, params, body)
        raise_for_retryable_status(response, vendor=VENDOR)
        raise_for_status_redacted(response)
        return response.json() or {}


def next_cursor(payload: dict[str, Any]) -> Optional[str]:
    """The `after` cursor of the next page, or None on the last page.

    The OpenAPI specs put the cursor fields directly under `pagination`; the pagination guide nests
    them under `pagination.pageInfo`, so both shapes are read.
    """
    pagination: dict[str, Any] = payload.get("pagination") or {}
    page_info = pagination.get("pageInfo")
    info: dict[str, Any] = page_info if isinstance(page_info, dict) else pagination
    if not info.get("hasNextPage"):
        return None
    return info.get("endCursor") or None


def _request_parts(
    endpoint: PleoEndpoint, company_id: Optional[str], performed_at_start: Optional[str]
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    params: dict[str, Any] = dict(endpoint.params)
    body: Optional[dict[str, Any]] = dict(endpoint.body) if endpoint.method == "POST" else None
    if endpoint.paginated:
        params["limit"] = PAGE_SIZE
    if company_id is not None and endpoint.company_param is not None:
        if endpoint.company_param == "body:companyId" and body is not None:
            body["companyId"] = company_id
        else:
            params[endpoint.company_param] = company_id
    if performed_at_start is not None and body is not None:
        body["performedAtStart"] = performed_at_start
    return params, body


class _Extractor:
    def __init__(
        self,
        client: PleoClient,
        endpoint: PleoEndpoint,
        manager: ResumableSourceManager[PleoResumeConfig],
        performed_at_start: Optional[str],
    ) -> None:
        self.client = client
        self.endpoint = endpoint
        self.manager = manager
        self.resume = manager.load_state() if manager.can_resume() else None
        # A resumed run keeps the start of the run it continues, so its cursors stay valid.
        if self.resume is not None and self.resume.performed_at_start is not None:
            performed_at_start = self.resume.performed_at_start
        self.performed_at_start = performed_at_start

    def _pages(self, company_id: Optional[str], after: Optional[str]) -> Iterator[list[dict[str, Any]]]:
        endpoint = self.endpoint
        params, body = _request_parts(endpoint, company_id, self.performed_at_start)
        while True:
            if after is not None:
                params["after"] = after
            payload = self.client.fetch(endpoint.method, endpoint.path, params, body)
            rows = [row for row in payload.get("data") or [] if isinstance(row, dict)]
            if company_id is not None:
                rows = [{"companyId": company_id, **row} for row in rows]
            after = next_cursor(payload) if endpoint.paginated else None
            if after is not None:
                self.manager.save_state(
                    PleoResumeConfig(company_id=company_id, after=after, performed_at_start=self.performed_at_start)
                )
            if rows:
                yield rows
            elif after is not None:
                self.manager.safe_point()
            if after is None:
                return

    def _company_ids(self) -> list[str]:
        ids: list[str] = []
        companies = PLEO_ENDPOINTS[COMPANIES]
        params, _ = _request_parts(companies, None, None)
        while True:
            payload = self.client.fetch("GET", companies.path, params)
            ids.extend(str(row["id"]) for row in payload.get("data") or [] if isinstance(row, dict) and row.get("id"))
            after = next_cursor(payload)
            if after is None:
                return sorted(set(ids))
            params["after"] = after

    def pages(self) -> Iterator[list[dict[str, Any]]]:
        if self.endpoint.company_param is None:
            yield from self._pages(None, self.resume.after if self.resume else None)
            return

        resume_company = self.resume.company_id if self.resume else None
        for company_id in self._company_ids():
            if resume_company is not None and company_id < resume_company:
                continue
            after = self.resume.after if self.resume and company_id == resume_company else None
            yield from self._pages(company_id, after)
            self.manager.save_state(
                PleoResumeConfig(company_id=_after_company(company_id), performed_at_start=self.performed_at_start)
            )
            self.manager.safe_point()


def _after_company(company_id: str) -> str:
    # The smallest string above this ID, so a resume skips the finished company.
    return company_id + "\x00"


def pleo_source(
    api_key: str,
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[PleoResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    definition = PLEO_ENDPOINTS.get(endpoint)
    if definition is None:
        raise ValueError(f"Unknown Pleo endpoint: {endpoint}")

    performed_at_start: Optional[str] = None
    if endpoint == ACCOUNTING_ENTRIES and should_use_incremental_field and db_incremental_field_last_value is not None:
        start = parse_datetime_or_epoch(db_incremental_field_last_value)
        if start is None:
            raise ValueError(f"Cannot read the incremental cursor {db_incremental_field_last_value!r} as a datetime")
        performed_at_start = format_datetime(start, "iso_z")

    extractor = _Extractor(PleoClient(api_key), definition, resumable_source_manager, performed_at_start)
    return SourceResponse(
        name=endpoint,
        items=extractor.pages,
        primary_keys=["id"],
        partition_mode="datetime" if definition.partition_key else None,
        partition_format="month" if definition.partition_key else None,
        partition_keys=[definition.partition_key] if definition.partition_key else None,
        on_complete=resumable_source_manager.clear_state,
    )


def validate_credentials(api_key: str) -> tuple[bool, Optional[str]]:
    try:
        response = PleoClient(api_key).request(
            "GET", PLEO_ENDPOINTS[COMPANIES].path, {"limit": 1}, None, VALIDATE_TIMEOUT
        )
    except requests.RequestException:
        return False, "Could not reach Pleo. Try again in a few minutes."
    if response.status_code == 200:
        return True, None
    if response.status_code == 401:
        return False, "Pleo rejected the API key. Check that you copied the whole key and that it has not expired."
    if response.status_code == 403:
        return False, "The Pleo API key cannot list companies. Create a key with the `companies:read` scope."
    return False, f"Pleo returned HTTP {response.status_code}"
