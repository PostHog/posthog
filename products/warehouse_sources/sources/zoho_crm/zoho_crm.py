import json
import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, NoReturn, Optional

import requests
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.sdk import (
    DEFAULT_RETRY,
    RESTClientNonRetryableError,
    RESTClientRetryableError,
    ResumableSourceManager,
    SourceResponse,
    _looks_like_json,
    _safe_url,
    coerce_datetime_to_utc,
    make_tracked_session,
)
from products.warehouse_sources.sources.zoho_crm.settings import (
    AUDITED_TIME_FIELD,
    CUSTOM_MODULE_GENERATED_TYPES,
    DEAL_CONTACT_ROLES_ENDPOINT,
    DEAL_ID_FIELD,
    DEAL_TIMELINE_ENDPOINT,
    DEALS_MODULE,
    MODIFIED_TIME_FIELD,
    PIPELINE_LAYOUT_ID_FIELD,
    PIPELINES_ENDPOINT,
    ZohoCRMEndpointConfig,
    endpoint_config,
)

DEFAULT_API_VERSION = "v8"


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class RegionHosts:
    accounts_host: str
    api_domain: str


# Zoho accounts are pinned to one data center; the accounts host mints the token and the
# API host serves the records. The token response also names the account's real API domain,
# which wins over this mapping when present.
ZOHO_REGIONS: dict[str, RegionHosts] = {
    "us": RegionHosts(accounts_host="https://accounts.zoho.com", api_domain="https://www.zohoapis.com"),
    "eu": RegionHosts(accounts_host="https://accounts.zoho.eu", api_domain="https://www.zohoapis.eu"),
    "in": RegionHosts(accounts_host="https://accounts.zoho.in", api_domain="https://www.zohoapis.in"),
    "au": RegionHosts(accounts_host="https://accounts.zoho.com.au", api_domain="https://www.zohoapis.com.au"),
    "jp": RegionHosts(accounts_host="https://accounts.zoho.jp", api_domain="https://www.zohoapis.jp"),
    "ca": RegionHosts(accounts_host="https://accounts.zohocloud.ca", api_domain="https://www.zohoapis.ca"),
    "cn": RegionHosts(accounts_host="https://accounts.zoho.com.cn", api_domain="https://www.zohoapis.com.cn"),
}

# Zoho answers a request that matched nothing with 204. It answers a conditional read whose
# records are all older than `If-Modified-Since` with 304. Both bodies are empty, and
# `raise_for_status()` lets 304 through, so each read site must check for both.
NO_CONTENT_STATUSES = frozenset({204, 304})

# Zoho caps `per_page` at 200.
PAGE_SIZE = 200
# `page`-based pagination stops at 2000 records (page * per_page); past that Zoho only
# serves further records through the response's `next_page_token`.
MAX_PAGE = 2000 // PAGE_SIZE
# Get Records accepts a bounded list of field API names, so wide modules are fetched as
# several field slices walked in lockstep and merged per page.
MAX_FIELDS_PER_REQUEST = 50
REQUEST_TIMEOUT_SECONDS = 60
# Contact roles only answer with the contact fields the request names. The role and the contact id
# always come back.
CONTACT_ROLE_FIELDS = "Full_Name,Email"

# Shown when the refresh-token exchange is rejected. The raw Zoho `error` code (e.g. `invalid_code`)
# is kept on the exception for logs but never surfaced to users, who can't act on it.
REFRESH_TOKEN_REJECTED_MESSAGE = (
    "Zoho CRM rejected your refresh token. Exchange a new code from your self client's Generate Code tab "
    "for a refresh token, then reconnect."
)
# Zoho also answers `invalid_client` for a client registered in another data center.
CLIENT_REJECTED_MESSAGE = (
    "Zoho CRM doesn't recognize this client in the data center you picked. Check the client ID and secret, "
    "and pick the data center your Zoho account uses."
)
CLIENT_SECRET_REJECTED_MESSAGE = (
    "Zoho CRM rejected your client secret. Copy it again from your self client, then reconnect."
)
# `invalid_client_secret` comes first because error patterns match as substrings.
TOKEN_ERROR_MESSAGES = {
    "invalid_client_secret": CLIENT_SECRET_REJECTED_MESSAGE,
    "invalid_client": CLIENT_REJECTED_MESSAGE,
}
TOKEN_REFRESH_FAILED_PREFIX = "Zoho CRM token refresh failed"


class ZohoCRMApiError(requests.HTTPError):
    """A structured 4xx Zoho CRM answers with its own `code`/`message` envelope.

    `raise_for_status()` alone discards the body, producing a body-less "400 Client Error:
    for url: ..." that can't be told apart from any other 400 — for example INVALID_MODULE,
    which Zoho returns for a module the org never enabled, from a scope or parameter problem.
    """


def _with_zoho_error_detail(error: requests.HTTPError) -> requests.HTTPError:
    """Fold Zoho's own `code`/`message` into `error`, when the response body carries one."""
    response = error.response
    try:
        body = response.json() if response is not None else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return error

    code = body.get("code")
    message = body.get("message") or ""
    if not code and not message:
        return error

    detail = f"{code}: {message}".rstrip(": ") if code else message
    return ZohoCRMApiError(f"{error} ({detail})", response=response)


def _raise_with_zoho_error_detail(error: requests.HTTPError) -> NoReturn:
    detailed = _with_zoho_error_detail(error)
    if detailed is error:
        # `raise error from error` makes the error its own cause, and Temporal's failure
        # converter recurses on the cause chain until it hits RecursionError.
        raise error
    raise detailed from error


class ZohoCRMAuthError(Exception):
    def __init__(self, error_code: Optional[str]) -> None:
        super().__init__(f"{TOKEN_REFRESH_FAILED_PREFIX}: {error_code or 'no access token returned'}")
        self.error_code = error_code

    @property
    def user_message(self) -> str:
        return TOKEN_ERROR_MESSAGES.get(self.error_code or "", REFRESH_TOKEN_REJECTED_MESSAGE)


@dataclasses.dataclass(frozen=True)
class ZohoCRMResumeConfig:
    # 1-based page number for the `page` pagination window.
    page: int = 1
    # One `next_page_token` per field slice, in slice order. Empty until Zoho starts
    # returning tokens (i.e. once the page window is exhausted).
    page_tokens: list[str] = dataclasses.field(default_factory=list)
    # Fan-out tables only: the last parent read, and the next page token inside it. An empty
    # token means that parent is done.
    parent_id: str = ""
    child_page_token: str = ""


def resolve_hosts(region: str) -> RegionHosts:
    hosts = ZOHO_REGIONS.get(region)
    if hosts is None:
        raise ValueError(f"Invalid Zoho CRM region: {region}")
    return hosts


def format_modified_since(value: Any) -> str:
    """Format an incremental cursor as the ISO 8601 timestamp `If-Modified-Since` expects."""
    parsed = coerce_datetime_to_utc(value)
    if parsed is None:
        return str(value)
    return parsed.strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _parse_json_body(response: requests.Response) -> Optional[Any]:
    """Decode a 2xx JSON body, or classify a body that does not decode.

    An empty body is a complete "no data" answer, so it becomes `None`. A body that starts as a
    JSON value is a truncated read and stays retryable. A body that never starts as JSON is an
    error, login, or maintenance page, which a retry can only fetch again, so it is non-retryable.
    """
    try:
        return response.json()
    except requests.exceptions.JSONDecodeError as e:
        if not response.content or not response.content.strip():
            return None
        # `_safe_url` drops the query string, which carries the page token and the field list.
        if not _looks_like_json(response.content):
            raise RESTClientNonRetryableError(f"Non-JSON response from {_safe_url(response.url)}") from e
        raise RESTClientRetryableError(f"Malformed JSON response from {_safe_url(response.url)}: {e}") from e


def chunk_fields(names: list[str], size: int = MAX_FIELDS_PER_REQUEST) -> list[list[str]]:
    """Split field API names into request-sized slices. An empty list means "no projection"."""
    if not names:
        return [[]]
    return [names[index : index + size] for index in range(0, len(names), size)]


# `DEFAULT_RETRY` retries only GET, HEAD, and OPTIONS. The token exchange is a POST, so a 5xx from
# the accounts host would otherwise fail the run on the first attempt. Repeating a refresh-token
# exchange is safe, because each exchange only mints a new access token.
ZOHO_RETRY = DEFAULT_RETRY.new(allowed_methods=frozenset(DEFAULT_RETRY.allowed_methods or ()) | {"POST"})


class ZohoCRMClient:
    """Minimal Zoho CRM client: refresh-token auth, regional hosts, JSON GETs.

    Status-code retries (429/5xx) come from the tracked session, for the token POST too (see
    `ZOHO_RETRY`), so nothing retries here.
    """

    def __init__(
        self,
        region: str,
        client_id: str,
        client_secret: str,
        refresh_token: str,
    ) -> None:
        hosts = resolve_hosts(region)
        self._accounts_host = hosts.accounts_host
        # Instance attribute (not the frozen hosts value) because the token response's
        # `api_domain` overrides it after auth.
        self._api_domain = hosts.api_domain
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        # capture=False keeps requests metered and logged but excludes them from HTTP sample
        # capture: Zoho responses carry raw CRM records (contacts, notes, emails, phone numbers,
        # free-text) and the token exchange returns the access token in a bare `access_token`
        # field — content the name-based scrubbers can't reliably redact.
        self._session = make_tracked_session(
            retry=ZOHO_RETRY, redact_values=(client_secret, refresh_token), capture=False
        )
        self._access_token: Optional[str] = None

    @property
    def api_domain(self) -> str:
        return self._api_domain

    def mint_access_token(self) -> str:
        response = self._session.post(
            f"{self._accounts_host}/oauth/v2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        body = _parse_json_body(response) or {}

        access_token = body.get("access_token")
        if not access_token:
            # Zoho answers a revoked or malformed refresh token with HTTP 200 and an `error` key.
            raise ZohoCRMAuthError(body.get("error"))

        api_domain = body.get("api_domain")
        if api_domain:
            # The token response names the data center that actually owns this account.
            self._api_domain = str(api_domain).rstrip("/")

        self._access_token = str(access_token)
        return self._access_token

    def get(
        self,
        path: str,
        params: Optional[dict[str, str]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> requests.Response:
        if self._access_token is None:
            self.mint_access_token()

        def _send() -> requests.Response:
            request_headers = {"Authorization": f"Zoho-oauthtoken {self._access_token}"}
            if headers:
                request_headers.update(headers)
            return self._session.get(
                f"{self._api_domain}{path}",
                params=params,
                headers=request_headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )

        response = _send()
        if response.status_code == 401:
            # Access tokens last an hour; a long sync outlives one.
            self.mint_access_token()
            response = _send()

        if response.status_code not in NO_CONTENT_STATUSES:
            response.raise_for_status()
        return response


def readable_field_names(client: ZohoCRMClient, api_version: str, module: str) -> list[str]:
    """Field API names Get Records can project for `module`, from the fields metadata API."""
    try:
        response = client.get(f"/crm/{api_version}/settings/fields", params={"module": module})
    except requests.HTTPError as e:
        _raise_with_zoho_error_detail(e)
    if response.status_code in NO_CONTENT_STATUSES:
        return []

    body = _parse_json_body(response)
    if body is None:
        return []

    names: list[str] = []
    for field in body.get("fields") or []:
        api_name = field.get("api_name")
        if not api_name:
            continue
        view_type = field.get("view_type")
        # `view_type.view` marks the fields Zoho will actually return on a read.
        if isinstance(view_type, dict) and view_type.get("view") is False:
            continue
        names.append(str(api_name))
    return names


def _fetch_page(
    client: ZohoCRMClient,
    api_version: str,
    path: str,
    data_key: str,
    params: dict[str, str],
    headers: Optional[dict[str, str]] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        response = client.get(f"/crm/{api_version}/{path}", params=params, headers=headers)
    except requests.HTTPError as e:
        _raise_with_zoho_error_detail(e)
    if response.status_code in NO_CONTENT_STATUSES:
        return [], {}

    body = _parse_json_body(response)
    if body is None:
        return [], {}

    return list(body.get(data_key) or []), dict(body.get("info") or {})


def _merge_slice(rows: dict[str, dict[str, Any]], order: list[str], records: list[dict[str, Any]]) -> None:
    """Fold one field slice's records into the page under construction, keyed by record id."""
    for position, record in enumerate(records):
        record_id = record.get("id")
        key = str(record_id) if record_id is not None else f"__position_{position}"
        if key not in rows:
            rows[key] = {}
            order.append(key)
        rows[key].update(record)


def _sort_params(
    config: ZohoCRMEndpointConfig,
    should_use_incremental_field: bool,
    incremental_field: Optional[str],
) -> dict[str, str]:
    if not config.is_module:
        return {}
    # Ascending order on the cursor field keeps the pipeline's watermark monotonic. Full
    # refreshes sort by the immutable id so page boundaries don't shift mid-sync.
    if config.incremental and should_use_incremental_field:
        return {"sort_by": incremental_field or MODIFIED_TIME_FIELD, "sort_order": "asc"}
    return {"sort_by": "id", "sort_order": "asc"}


def get_rows(
    client: ZohoCRMClient,
    api_version: str,
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
    logger: FilteringBoundLogger,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: Optional[str] = None,
) -> Iterator[list[dict[str, Any]]]:
    if endpoint == PIPELINES_ENDPOINT:
        yield from get_pipeline_rows(client, api_version, resumable_source_manager)
        return
    if endpoint == DEAL_TIMELINE_ENDPOINT:
        yield from get_deal_timeline_rows(
            client,
            api_version,
            resumable_source_manager,
            logger,
            db_incremental_field_last_value if should_use_incremental_field else None,
        )
        return
    if endpoint == DEAL_CONTACT_ROLES_ENDPOINT:
        yield from get_deal_contact_role_rows(client, api_version, resumable_source_manager, logger)
        return

    config = endpoint_config(endpoint)
    if not config.paginated:
        records, _ = _fetch_page(client, api_version, config.path, config.data_key, dict(config.extra_params or {}))
        if records:
            yield records
        return

    headers: dict[str, str] = {}
    if config.incremental and should_use_incremental_field and db_incremental_field_last_value is not None:
        headers["If-Modified-Since"] = format_modified_since(db_incremental_field_last_value)

    base_params: dict[str, str] = {"per_page": str(PAGE_SIZE)}
    base_params.update(config.extra_params or {})
    base_params.update(_sort_params(config, should_use_incremental_field, incremental_field))

    field_slices: list[list[str]] = [[]]
    if config.is_module:
        field_slices = chunk_fields(readable_field_names(client, api_version, config.path))

    page = 1
    page_tokens: list[str] = []
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None:
        page = max(resume.page, 1)
        # Page tokens encode the exact query that produced them, so a changed slice count
        # (a field added or removed since the checkpoint) invalidates them.
        if len(resume.page_tokens) == len(field_slices) and all(resume.page_tokens):
            page_tokens = list(resume.page_tokens)
        elif page > MAX_PAGE:
            # Past the page window with no usable token there is no way back in — restart.
            page = 1

    while True:
        rows: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        info: dict[str, Any] = {}
        next_tokens: list[str] = []

        for index, fields in enumerate(field_slices):
            params = dict(base_params)
            if fields:
                params["fields"] = ",".join(fields)
            token = page_tokens[index] if index < len(page_tokens) else ""
            if token:
                params["page_token"] = token
            else:
                params["page"] = str(page)

            records, slice_info = _fetch_page(client, api_version, config.path, config.data_key, params, headers)
            if index == 0:
                info = slice_info
            _merge_slice(rows, order, records)
            next_tokens.append(str(slice_info.get("next_page_token") or ""))

        page_rows = [rows[key] for key in order]
        if page_rows:
            yield page_rows

        if not page_rows or not info.get("more_records"):
            break

        page += 1
        # A token is only usable when every slice got one — a half-tokenized page would walk
        # the slices to different offsets and merge unrelated records.
        page_tokens = next_tokens if all(next_tokens) else []
        if not page_tokens and page > MAX_PAGE:
            logger.warning(
                "Zoho CRM stopped paginating at the 2000-record page limit without a next page token",
                endpoint=endpoint,
                page=page,
            )
            break

        resumable_source_manager.save_state(ZohoCRMResumeConfig(page=page, page_tokens=page_tokens))

    resumable_source_manager.clear_state()


def get_pipeline_rows(
    client: ZohoCRMClient,
    api_version: str,
    resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    """Pipelines of every Deals layout. The pipeline API only answers for one layout at a time."""
    layouts, _ = _fetch_page(client, api_version, "settings/layouts", "layouts", {"module": DEALS_MODULE})
    for layout in layouts:
        layout_id = layout.get("id")
        if layout_id is None:
            continue
        pipelines, _ = _fetch_page(
            client, api_version, "settings/pipeline", "pipeline", {PIPELINE_LAYOUT_ID_FIELD: str(layout_id)}
        )
        if pipelines:
            yield [{**pipeline, PIPELINE_LAYOUT_ID_FIELD: str(layout_id)} for pipeline in pipelines]
        else:
            resumable_source_manager.safe_point()


def _timeline_filters(since: Any, until: datetime) -> str:
    return json.dumps(
        {
            "field": {"api_name": AUDITED_TIME_FIELD},
            "comparator": "between",
            "value": [format_modified_since(since), format_modified_since(until)],
        }
    )


def _compare_ids(left: str, right: str) -> int:
    """Order two Zoho record ids. They are numeric strings, so compare them as numbers."""
    if left.isdigit() and right.isdigit():
        left_key, right_key = int(left), int(right)
        return (left_key > right_key) - (left_key < right_key)
    return (left > right) - (left < right)


@dataclasses.dataclass(frozen=True)
class DealChildRequest:
    """A list endpoint read once per deal, at `/Deals/{deal_id}/{path}`."""

    endpoint: str
    path: str
    data_key: str
    # Sent on every page.
    params: dict[str, str]
    # Sent only on a page without a page token.
    first_page_params: dict[str, str]


def get_deal_child_rows(
    client: ZohoCRMClient,
    api_version: str,
    resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
    logger: FilteringBoundLogger,
    child: DealChildRequest,
    deal_headers: Optional[dict[str, str]] = None,
) -> Iterator[list[dict[str, Any]]]:
    """Rows of `child` for every deal, read one deal at a time, each tagged with its deal id."""
    # Only the id is needed. An id sort keeps page boundaries still while deals change mid-sync.
    deal_params = {
        "per_page": str(PAGE_SIZE),
        "fields": f"id,{MODIFIED_TIME_FIELD}",
        "sort_by": "id",
        "sort_order": "asc",
    }

    page, page_token, resume_deal_id, child_token = 1, "", "", ""
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None:
        page = max(resume.page, 1)
        page_token = resume.page_tokens[0] if resume.page_tokens else ""
        resume_deal_id, child_token = resume.parent_id, resume.child_page_token
        if not page_token and page > MAX_PAGE:
            page, resume_deal_id, child_token = 1, "", ""

    while True:
        params = dict(deal_params)
        if page_token:
            params["page_token"] = page_token
        else:
            params["page"] = str(page)
        deals, info = _fetch_page(client, api_version, DEALS_MODULE, "data", params, deal_headers)
        deal_ids = [str(deal["id"]) for deal in deals if deal.get("id") is not None]
        current_tokens = [page_token] if page_token else []

        for deal_id in deal_ids:
            # Deals come in id order, so the saved id still places the resume point when deals
            # before it were deleted or added between attempts.
            if resume_deal_id:
                order = _compare_ids(deal_id, resume_deal_id)
                if order < 0 or (order == 0 and not child_token):
                    continue
                if order > 0:
                    child_token = ""
                resume_deal_id = ""
            while True:
                request_params = dict(child.params)
                if child_token:
                    request_params["page_token"] = child_token
                else:
                    request_params.update(child.first_page_params)
                rows, child_info = _fetch_page(
                    client, api_version, f"{DEALS_MODULE}/{deal_id}/{child.path}", child.data_key, request_params
                )
                next_child = str(child_info.get("next_page_token") or "")
                child_token = next_child if child_info.get("more_records") else ""
                resumable_source_manager.save_state(
                    ZohoCRMResumeConfig(
                        page=page,
                        page_tokens=current_tokens,
                        parent_id=deal_id,
                        child_page_token=child_token,
                    )
                )
                if rows:
                    yield [{**row, DEAL_ID_FIELD: deal_id} for row in rows]
                else:
                    resumable_source_manager.safe_point()
                if not child_token:
                    break

        if not deals or not info.get("more_records"):
            break
        page += 1
        page_token = str(info.get("next_page_token") or "")
        if not page_token and page > MAX_PAGE:
            logger.warning(
                "Zoho CRM stopped paginating at the 2000-record page limit without a next page token",
                endpoint=child.endpoint,
                page=page,
            )
            break

    resumable_source_manager.clear_state()


def get_deal_timeline_rows(
    client: ZohoCRMClient,
    api_version: str,
    resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
    logger: FilteringBoundLogger,
    db_incremental_field_last_value: Optional[Any] = None,
) -> Iterator[list[dict[str, Any]]]:
    """Timeline entries of every deal.

    An incremental run reads only the deals modified since the watermark, and only their
    entries since then. An entry that does not change the deal itself, such as a note added
    to it, does not move `Modified_Time`, so an incremental run can miss it until the deal next
    changes.
    """
    deal_headers: dict[str, str] = {}
    timeline_params: dict[str, str] = {"sort_by": AUDITED_TIME_FIELD}
    if db_incremental_field_last_value is not None:
        deal_headers["If-Modified-Since"] = format_modified_since(db_incremental_field_last_value)
        timeline_params["filters"] = _timeline_filters(db_incremental_field_last_value, datetime.now(UTC))
    yield from get_deal_child_rows(
        client,
        api_version,
        resumable_source_manager,
        logger,
        # Zoho refuses `per_page` next to `page_token` on the timeline.
        DealChildRequest(
            endpoint=DEAL_TIMELINE_ENDPOINT,
            path="__timeline",
            data_key="__timeline",
            params=timeline_params,
            first_page_params={"per_page": str(PAGE_SIZE)},
        ),
        deal_headers,
    )


def get_deal_contact_role_rows(
    client: ZohoCRMClient,
    api_version: str,
    resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
    logger: FilteringBoundLogger,
) -> Iterator[list[dict[str, Any]]]:
    """Contacts of every deal with the role each plays on it. Each row's `id` is the contact id."""
    yield from get_deal_child_rows(
        client,
        api_version,
        resumable_source_manager,
        logger,
        DealChildRequest(
            endpoint=DEAL_CONTACT_ROLES_ENDPOINT,
            path="Contact_Roles",
            data_key="data",
            params={"fields": CONTACT_ROLE_FIELDS},
            first_page_params={},
        ),
    )


def list_custom_modules(client: ZohoCRMClient, api_version: str) -> list[str]:
    """API names of the org's custom and linking modules that Get Records can read."""
    try:
        response = client.get(f"/crm/{api_version}/settings/modules")
    except requests.HTTPError as e:
        _raise_with_zoho_error_detail(e)
    if response.status_code in NO_CONTENT_STATUSES:
        return []
    body = _parse_json_body(response) or {}

    names: list[str] = []
    for module in body.get("modules") or []:
        api_name = module.get("api_name")
        if not api_name:
            continue
        if module.get("generated_type") not in CUSTOM_MODULE_GENERATED_TYPES or module.get("api_supported") is False:
            continue
        names.append(str(api_name))
    return names


def discover_custom_modules(
    region: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    api_version: str = DEFAULT_API_VERSION,
) -> list[str]:
    return list_custom_modules(ZohoCRMClient(region, client_id, client_secret, refresh_token), api_version)


def validate_credentials(
    region: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    api_version: str = DEFAULT_API_VERSION,
) -> tuple[bool, Optional[str]]:
    try:
        client = ZohoCRMClient(region, client_id, client_secret, refresh_token)
    except ValueError as e:
        return False, str(e)

    try:
        client.get(f"/crm/{api_version}/settings/modules")
    except ZohoCRMAuthError as e:
        return False, e.user_message
    except Exception:
        return False, None
    return True, None


def zoho_crm_source(
    region: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
    endpoint: str,
    api_version: str,
    resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
    logger: FilteringBoundLogger,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: Optional[str] = None,
) -> SourceResponse:
    config = endpoint_config(endpoint)

    def items() -> Iterator[list[dict[str, Any]]]:
        return get_rows(
            client=ZohoCRMClient(region, client_id, client_secret, refresh_token),
            api_version=api_version,
            endpoint=endpoint,
            resumable_source_manager=resumable_source_manager,
            logger=logger,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            incremental_field=incremental_field,
        )

    return SourceResponse(
        name=endpoint,
        items=items,
        primary_keys=list(config.primary_keys),
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        sort_mode=config.sort_mode,
    )
