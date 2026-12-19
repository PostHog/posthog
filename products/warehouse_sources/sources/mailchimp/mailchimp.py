import json
import socket
import hashlib
import dataclasses
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional

from requests import Request, Response, Session
from requests.exceptions import ChunkedEncodingError, HTTPError, RequestException
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter
from urllib3 import exceptions as urllib3_exceptions

from products.warehouse_sources.sources.mailchimp.settings import (
    MAILCHIMP_ENDPOINTS,
    MAX_PAGE_SIZE,
    MailchimpEndpointConfig,
    MailchimpEventsConfig,
    MailchimpPagination,
    MailchimpParentConfig,
)
from products.warehouse_sources.sources.sdk import (
    BasePaginator,
    EndpointResource,
    ExternalDataSchemaSyncType,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    make_tracked_session,
    parse_datetime_value,
    rest_api_resource,
)

REQUEST_TIMEOUT_SECONDS = 120
MAX_RETRY_ATTEMPTS = 5
EVENT_CUTOFF_MARGIN = timedelta(minutes=10)
# Mailchimp does not say how soon an event shows up in a report, so each run re-reads this much.
EVENT_LOOKBACK = timedelta(days=1)
EVENT_MEMBER_FIELDS = ("list_id", "email_id", "email_address")
EVENT_TABLE_APPEND_ERROR = "Mailchimp event tables do not support append sync"


class MailchimpRetryableError(Exception):
    pass


MAILCHIMP_CONNECTION_DROPPED_ERROR = "Connection broken: the response ended before Mailchimp finished sending it"


@retry(
    retry=retry_if_exception_type(MailchimpRetryableError),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    wait=wait_exponential_jitter(initial=2, max=90),
    reraise=True,
)
def _get_with_retry(
    session: Session, url: str, params: dict[str, Any] | None = None, timeout: int = REQUEST_TIMEOUT_SECONDS
) -> Response:
    # Mailchimp's account-level rate limit windows can outlast the transport-level retry
    # already in `make_tracked_session`, so back off further here on 429/5xx.
    try:
        response = session.get(url, params=params, timeout=timeout)
    except ChunkedEncodingError as e:
        # `stream` is never passed, so `requests` reads the whole body inside `session.get`
        # itself: a connection dropped mid-chunk surfaces here. It's a bare `RequestException`,
        # not a `ConnectionError` subclass, so neither the tracked adapter's retry nor the
        # `HTTPError` handling below ever sees it. Transient like a 5xx, so retry it the same way.
        # `str(e)` can carry raw bytes read off the wire (a malformed chunk-size line), and
        # Mailchimp responses hold subscriber PII and campaign content that capture=False keeps
        # out of samples for the same reason — so a fixed, matchable message replaces it, and
        # `from None` drops the chain, to keep those bytes out of sync logs and error tracking.
        raise MailchimpRetryableError(f"{MAILCHIMP_CONNECTION_DROPPED_ERROR} ({type(e).__name__})") from None

    try:
        response.raise_for_status()
    except HTTPError as e:
        # Reraise 429/5xx under a retryable type but keep `raise_for_status`'s wording verbatim:
        # a failure that outlives this retry budget is classified downstream by message
        # (`import_data_sync` matching `MailchimpSource.get_retryable_errors`), so rephrasing it
        # here would make those "429 Client Error"/"Server Error" prefixes stop matching.
        if response.status_code == 429 or response.status_code >= 500:
            raise MailchimpRetryableError(str(e)) from e
        raise

    return response


@dataclasses.dataclass(frozen=False)
class MailchimpResumeConfig:
    """Resume state for Mailchimp endpoints.

    - ``contacts`` fans out over audience lists and paginates members within
      each; its checkpoint is ``(list_id, offset)``.
    - ``lists``/``campaigns``/``reports`` go through the shared ``rest_api_resource``
      path using ``MailchimpPaginator`` (offset/count); their checkpoint is just
      ``offset`` and ``list_id`` is ``None``.
    - Fan-out endpoints (report/list/campaign sub-resources) checkpoint the ordered
      chain of parent ids alongside the offset, so a resume picks the same parent
      back up rather than restarting the whole fan-out.

    On resume we re-request the saved page; duplicates are deduped by the
    primary key.
    """

    offset: int
    list_id: Optional[str] = None
    parent_ids: Optional[list[str]] = None
    events_until: Optional[str] = None


INVALID_API_KEY_FORMAT_ERROR = (
    "This isn't a valid Mailchimp API key. Copy the full key, which ends in your data center such as -us6, "
    "from Profile > Extras > API keys, then reconnect."
)


INVALID_DATA_CENTER_ERROR = (
    "Your Mailchimp API key ends in a data center that doesn't exist. "
    "Copy the full key from your Mailchimp account, including the part after the dash, then try again."
)

MAILCHIMP_UNREACHABLE_ERROR = "Couldn't reach Mailchimp to check your API key. Try again in a few minutes."

# The resolver failing (unreachable, timed out, out of memory) says nothing about the name.
_TEMPORARY_RESOLUTION_ERRNOS = frozenset({socket.EAI_AGAIN, socket.EAI_SYSTEM, socket.EAI_MEMORY})

# urllib3 2.x raises NameResolutionError; 1.x only leaves the socket.gaierror in the chain.
_DNS_ERROR_TYPES: tuple[type[BaseException], ...] = tuple(
    t for t in (socket.gaierror, getattr(urllib3_exceptions, "NameResolutionError", None)) if t is not None
)


def _is_dns_resolution_failure(error: BaseException) -> bool:
    """Whether the host name does not resolve, found anywhere in the exception chain, its args or urllib3's `reason`.

    A resolver outage (EAI_AGAIN and similar) is not a verdict on the name, so it does not count.
    """
    pending: list[Any] = [error]
    seen: set[int] = set()
    name_not_found = False
    while pending:
        current = pending.pop()
        if id(current) in seen or not isinstance(current, BaseException):
            continue
        seen.add(id(current))
        if isinstance(current, socket.gaierror) and current.errno in _TEMPORARY_RESOLUTION_ERRNOS:
            return False
        name_not_found = name_not_found or isinstance(current, _DNS_ERROR_TYPES)
        pending.extend([current.__cause__, current.__context__, getattr(current, "reason", None), *current.args])
    return name_not_found


def extract_data_center(api_key: str) -> str:
    """Extract data center from Mailchimp API key.

    Mailchimp API keys are in format: key-dc (e.g., "0123456789abcdef-us6")
    The data center suffix determines the API subdomain.
    """
    if "-" not in api_key:
        raise ValueError(INVALID_API_KEY_FORMAT_ERROR)
    dc = api_key.split("-")[-1]
    if not dc.isalnum():
        raise ValueError(INVALID_API_KEY_FORMAT_ERROR)
    return dc


def _format_incremental_value(value: Any) -> str:
    """Format incremental field value as ISO string for Mailchimp API filters."""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%S+00:00")
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time()).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    return str(value)


class MailchimpPaginator(BasePaginator):
    """Paginator for Mailchimp API using offset/count pagination."""

    def __init__(self, page_size: int = 1000) -> None:
        super().__init__()
        self._page_size = page_size
        self._offset = 0
        self._total_items: int | None = None

    def init_request(self, request: Request) -> None:
        # Always set offset/count so that (a) a seeded resume offset is honoured
        # on the first request, and (b) fresh runs start from offset=0 explicitly.
        if request.params is None:
            request.params = {}
        request.params["offset"] = self._offset
        request.params["count"] = self._page_size

    def update_state(self, response: Response, data: list[Any] | None = None) -> None:
        res = response.json()

        if not res:
            self._has_next_page = False
            return

        self._total_items = res.get("total_items", 0)
        self._offset += self._page_size
        self._has_next_page = self._offset < self._total_items

    def update_request(self, request: Request) -> None:
        if request.params is None:
            request.params = {}

        request.params["offset"] = self._offset
        request.params["count"] = self._page_size

    def get_resume_state(self) -> Optional[dict[str, Any]]:
        # rest_client only calls this when has_next_page is True, so ``_offset``
        # already points at the page we still need to fetch.
        return {"offset": self._offset}

    def set_resume_state(self, state: dict[str, Any]) -> None:
        offset = state.get("offset")
        if offset is not None:
            self._offset = int(offset)
            self._has_next_page = True


def _incremental_query_params(
    config: MailchimpEndpointConfig,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any = None,
    incremental_field: str | None = None,
) -> dict[str, str]:
    """Map the user's chosen cursor field onto Mailchimp's server-side `since_*` filter.

    Endpoints that expose no such filter return an empty dict and fall back to full refresh.
    """
    if not should_use_incremental_field or not db_incremental_field_last_value:
        return {}

    field = incremental_field or config.default_incremental_field
    param = config.incremental_params.get(field) if field else None
    if param is None:
        return {}

    return {param: _format_incremental_value(db_incremental_field_last_value)}


def get_resource(
    name: str,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any = None,
    incremental_field: str | None = None,
) -> EndpointResource:
    """Build endpoint resource configuration for a Mailchimp endpoint."""
    config = MAILCHIMP_ENDPOINTS[name]

    params: dict[str, Any] = {
        "count": config.page_size,
        **_incremental_query_params(
            config, should_use_incremental_field, db_incremental_field_last_value, incremental_field
        ),
    }

    return {
        "name": config.name,
        "table_name": config.name,
        "write_disposition": {
            "disposition": "merge",
            "strategy": "upsert",
        }
        if should_use_incremental_field
        else "replace",
        "endpoint": {
            "data_selector": config.data_selector,
            "path": config.path,
            "params": params,
        },
        "table_format": "delta",
    }


def validate_credentials(api_key: str) -> tuple[bool, str | None]:
    """Validate Mailchimp API credentials by making a test request."""
    try:
        dc = extract_data_center(api_key)
    except ValueError as e:
        return False, str(e)

    url = f"https://{dc}.api.mailchimp.com/3.0/ping"

    try:
        response = _mailchimp_session(api_key).get(url, timeout=10)

        if response.status_code == 200:
            return True, None

        if response.status_code == 401:
            return False, "Invalid API key"

        if response.status_code == 403:
            return False, "API key does not have required permissions"

        try:
            error_data = response.json()
            detail = error_data.get("detail", response.text)
            return False, detail
        except Exception:
            pass

        return False, response.text
    except RequestException as e:
        if _is_dns_resolution_failure(e):
            return False, INVALID_DATA_CENTER_ERROR
        return False, MAILCHIMP_UNREACHABLE_ERROR


def _fetch_all_lists(api_key: str, dc: str) -> list[dict[str, Any]]:
    """Fetch all lists/audiences from Mailchimp."""
    lists: list[dict[str, Any]] = []
    offset = 0
    page_size = 1000

    # One session for the whole pagination loop so urllib3's connection
    # pool keeps the TLS connection warm across pages.
    session = _mailchimp_session(api_key)

    while True:
        response = _get_with_retry(
            session,
            f"https://{dc}.api.mailchimp.com/3.0/lists",
            params={"count": page_size, "offset": offset},
            timeout=120,
        )

        data = response.json()
        lists.extend(data.get("lists", []))

        total_items = data.get("total_items", 0)
        offset += page_size

        if offset >= total_items:
            break

    return lists


def _fetch_contacts_for_list(
    api_key: str,
    dc: str,
    list_id: str,
    since_last_changed: str | None,
    resumable_source_manager: ResumableSourceManager[MailchimpResumeConfig],
    start_offset: int = 0,
) -> Iterator[dict[str, Any]]:
    """Fetch all contacts for a specific list with pagination."""
    offset = start_offset
    page_size = 1000

    # One session for the whole pagination loop — see `_fetch_all_lists`.
    session = _mailchimp_session(api_key)

    while True:
        params: dict[str, str | int] = {
            "count": page_size,
            "offset": offset,
        }
        if since_last_changed:
            params["since_last_changed"] = since_last_changed

        response = _get_with_retry(
            session,
            f"https://{dc}.api.mailchimp.com/3.0/lists/{list_id}/members",
            params=params,
            timeout=120,
        )

        data = response.json()
        contacts = data.get("members", [])

        if not contacts:
            break

        # Save the checkpoint for the page we just fetched *before* yielding.
        # On resume we re-fetch this page — duplicates are deduped by (list_id, id).
        resumable_source_manager.save_state(MailchimpResumeConfig(list_id=list_id, offset=offset))

        for contact in contacts:
            contact["list_id"] = list_id
            yield contact

        total_items = data.get("total_items", 0)
        offset += page_size

        if offset >= total_items:
            break


def _get_contacts_iterator(
    api_key: str,
    resumable_source_manager: ResumableSourceManager[MailchimpResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
) -> Iterator[dict[str, Any]]:
    """Fetch contacts from all lists."""
    dc = extract_data_center(api_key)

    since_last_changed: str | None = None
    if should_use_incremental_field and db_incremental_field_last_value:
        since_last_changed = _format_incremental_value(db_incremental_field_last_value)

    lists = _fetch_all_lists(api_key, dc)

    # Only honour the saved checkpoint if its list_id still exists; otherwise fall back to a fresh run.
    resume_config: MailchimpResumeConfig | None = None
    if resumable_source_manager.can_resume():
        loaded = resumable_source_manager.load_state()
        if loaded is not None and any(lst["id"] == loaded.list_id for lst in lists):
            resume_config = loaded

    for lst in lists:
        list_id = lst["id"]

        if resume_config is not None:
            if list_id != resume_config.list_id:
                continue
            start_offset = resume_config.offset
            resume_config = None
        else:
            start_offset = 0

        yield from _fetch_contacts_for_list(
            api_key,
            dc,
            list_id,
            since_last_changed,
            resumable_source_manager,
            start_offset=start_offset,
        )


def _mailchimp_session(api_key: str) -> Session:
    # capture=False keeps requests metered and logged but excludes their bodies from HTTP sample
    # capture: Mailchimp responses carry subscriber PII (email addresses, activity), campaign
    # content, feedback, and ecommerce orders that the name-based scrubbers can't reliably redact.
    return make_tracked_session(
        headers={
            "Authorization": f"apikey {api_key}",
            "Accept": "application/json",
        },
        redact_values=(api_key,),
        capture=False,
    )


def _iter_pages(
    session: Session,
    base_url: str,
    path: str,
    data_selector: str,
    pagination: MailchimpPagination,
    page_size: int,
    extra_params: dict[str, str],
    start_offset: int = 0,
    tolerate_trailing_400: bool = False,
) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """Yield ``(offset, records)`` for one Mailchimp collection endpoint.

    Only `count`/`offset` endpoints loop; the others return their whole collection in a
    single request, so sending pagination params they don't declare is avoided.
    """
    offset = start_offset

    while True:
        params: dict[str, Any] = dict(extra_params)
        if pagination in ("offset", "count_only"):
            params["count"] = page_size
        if pagination == "offset":
            params["offset"] = offset

        try:
            response = _get_with_retry(session, f"{base_url}{path}", params=params, timeout=REQUEST_TIMEOUT_SECONDS)
        except HTTPError as e:
            # A walk filtered by a `since_*` param reports `total_items` for more pages than it can
            # actually serve, so a later page of an otherwise-succeeding walk 400s once Mailchimp's
            # usable range for that filter runs out. The first page of a walk never hits this, so a
            # genuinely malformed request still raises there. Treat the rest like reaching the end.
            if (
                tolerate_trailing_400
                and pagination == "offset"
                and offset > start_offset
                and e.response is not None
                and e.response.status_code == 400
            ):
                return
            raise

        data = response.json()
        records = data.get(data_selector) or []

        yield offset, records

        # Only `total_items` ends the walk, because a `since_*` filter can empty a page in the middle.
        if pagination != "offset":
            return

        total_items = data.get("total_items", 0)
        offset += page_size

        if offset >= total_items:
            return


def _resolve_parent_id_maps(
    session: Session,
    base_url: str,
    parents: tuple[MailchimpParentConfig, ...],
) -> list[dict[str, str]]:
    """Walk the fan-out chain and return one id map per leaf parent combination.

    Each map is keyed by ``inject_as``, so it both formats the child path and supplies the
    parent columns written onto every child row.
    """
    id_maps: list[dict[str, str]] = [{}]

    for parent in parents:
        next_maps: list[dict[str, str]] = []
        for id_map in id_maps:
            for _, records in _iter_pages(
                session,
                base_url,
                parent.path.format(**id_map),
                parent.data_selector,
                "offset",
                MAX_PAGE_SIZE,
                parent.extra_params,
            ):
                for record in records:
                    parent_id = record.get(parent.id_field)
                    if parent_id is None:
                        continue
                    next_maps.append({**id_map, parent.inject_as: str(parent_id)})
        id_maps = next_maps

    return id_maps


def _event_cutoff(
    config: MailchimpEndpointConfig,
    should_use_incremental_field: bool,
    resume_config: Optional[MailchimpResumeConfig],
) -> Optional[datetime]:
    """The newest event time an incremental run keeps.

    A fan-out reads one campaign after another, so an event can land on a page the run already read.
    A cursor past that event would skip it for good, so the run keeps only events from before it
    started, less a margin for clock skew with Mailchimp, and the next run reads the rest. A resumed
    attempt keeps the first attempt's cutoff, because the pages read before the hand-off used it.
    """
    if config.events is None or not should_use_incremental_field:
        return None
    if resume_config is not None and resume_config.events_until is not None:
        return datetime.fromisoformat(resume_config.events_until)
    return datetime.now(UTC) - EVENT_CUTOFF_MARGIN


def _explode_records(
    records: list[dict[str, Any]],
    events: MailchimpEventsConfig,
    id_map: dict[str, str],
    events_until: Optional[datetime],
) -> Iterator[dict[str, Any]]:
    """One row per event in each record's events array, carrying the recipient's stable fields."""
    for record in records:
        member = {key: record[key] for key in EVENT_MEMBER_FIELDS if key in record}
        occurrences: Counter[str] = Counter()
        for event in record.get(events.array_field) or []:
            moment = parse_datetime_value(event.get("timestamp"))
            # Mailchimp gives events no id and opens no `url`, so the id hashes fixed fields plus an
            # occurrence count, which stays stable because identical events share a timestamp.
            identity = json.dumps(
                {
                    **id_map,
                    "email_id": record.get("email_id"),
                    **{key: event.get(key) for key in events.key_fields},
                    "timestamp": moment.isoformat() if moment else event.get("timestamp"),
                },
                sort_keys=True,
            )
            occurrences[identity] += 1
            if events_until is not None and moment is not None and moment > events_until:
                continue
            event_id = hashlib.sha256(f"{identity}#{occurrences[identity]}".encode()).hexdigest()
            yield {**member, **event, "event_id": event_id}


def _fetch_endpoint_rows(
    session: Session,
    base_url: str,
    config: MailchimpEndpointConfig,
    path: str,
    id_map: dict[str, str],
    extra_params: dict[str, str],
    start_offset: int,
    resumable_source_manager: ResumableSourceManager[MailchimpResumeConfig],
    parent_ids: Optional[list[str]],
    events_until: Optional[datetime],
) -> Iterator[dict[str, Any]]:
    if config.single_object:
        response = _get_with_retry(
            session, f"{base_url}{path}", params=dict(extra_params), timeout=REQUEST_TIMEOUT_SECONDS
        )
        record = response.json()
        if isinstance(record, dict):
            yield {**record, **id_map}
        return

    for offset, records in _iter_pages(
        session,
        base_url,
        path,
        config.data_selector,
        config.pagination,
        config.page_size,
        extra_params,
        start_offset,
        tolerate_trailing_400=bool(extra_params),
    ):
        if config.pagination == "offset":
            # Checkpoint the page we are about to yield, matching the contacts path: a resume
            # re-fetches it and the primary key dedupes the overlap.
            resumable_source_manager.save_state(
                MailchimpResumeConfig(
                    offset=offset,
                    parent_ids=parent_ids,
                    events_until=events_until.isoformat() if events_until else None,
                )
            )

        rows = _explode_records(records, config.events, id_map, events_until) if config.events else records
        yielded = False
        for row in rows:
            yielded = True
            yield {**row, **id_map}
        if not yielded:
            resumable_source_manager.safe_point()


def _get_endpoint_iterator(
    api_key: str,
    config: MailchimpEndpointConfig,
    resumable_source_manager: ResumableSourceManager[MailchimpResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    incremental_field: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Fetch an endpoint that the shared `rest_api_resource` path can't express.

    That means anything fanning out over a parent resource, and the handful of collections
    Mailchimp serves without `count`/`offset` pagination.
    """
    dc = extract_data_center(api_key)
    base_url = f"https://{dc}.api.mailchimp.com/3.0"
    session = _mailchimp_session(api_key)

    extra_params = _incremental_query_params(
        config, should_use_incremental_field, db_incremental_field_last_value, incremental_field
    )

    if not config.parents:
        start_offset = 0
        top_level_resume: MailchimpResumeConfig | None = None
        if config.pagination == "offset" and resumable_source_manager.can_resume():
            loaded = resumable_source_manager.load_state()
            if loaded is not None and loaded.parent_ids is None:
                start_offset = loaded.offset
                top_level_resume = loaded

        yield from _fetch_endpoint_rows(
            session,
            base_url,
            config,
            config.path,
            {},
            extra_params,
            start_offset,
            resumable_source_manager,
            parent_ids=None,
            events_until=_event_cutoff(config, should_use_incremental_field, top_level_resume),
        )
        return

    id_maps = _resolve_parent_id_maps(session, base_url, config.parents)
    parent_keys = [parent.inject_as for parent in config.parents]

    # Only honour the saved checkpoint if its parent chain still exists; otherwise fall back
    # to a fresh run rather than silently syncing nothing.
    resume_config: MailchimpResumeConfig | None = None
    if resumable_source_manager.can_resume():
        loaded = resumable_source_manager.load_state()
        if loaded is not None and loaded.parent_ids is not None:
            known_chains = {tuple(id_map[key] for key in parent_keys) for id_map in id_maps}
            if tuple(loaded.parent_ids) in known_chains:
                resume_config = loaded
    events_until = _event_cutoff(config, should_use_incremental_field, resume_config)

    for id_map in id_maps:
        parent_ids = [id_map[key] for key in parent_keys]

        if resume_config is not None:
            if parent_ids != list(resume_config.parent_ids or []):
                continue
            start_offset = resume_config.offset
            resume_config = None
        else:
            start_offset = 0

        yield from _fetch_endpoint_rows(
            session,
            base_url,
            config,
            config.path.format(**id_map),
            id_map,
            extra_params,
            start_offset,
            resumable_source_manager,
            parent_ids=parent_ids,
            events_until=events_until,
        )


def mailchimp_source(
    api_key: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[MailchimpResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    incremental_field: str | None = None,
    sync_type: Optional[ExternalDataSchemaSyncType] = None,
) -> SourceResponse:
    """Create a Mailchimp data source for the specified endpoint."""
    endpoint_config = MAILCHIMP_ENDPOINTS[endpoint]

    if endpoint_config.events is not None:
        # The schema API does not enforce `supports_append`, and append would keep re-read events.
        if sync_type == ExternalDataSchemaSyncType.APPEND:
            raise ValueError(EVENT_TABLE_APPEND_ERROR)
        if isinstance(db_incremental_field_last_value, datetime):
            db_incremental_field_last_value -= EVENT_LOOKBACK

    # Contacts endpoint is special - fetches from all lists
    if endpoint == "contacts":
        return SourceResponse(
            name=endpoint,
            items=lambda: _get_contacts_iterator(
                api_key,
                resumable_source_manager,
                should_use_incremental_field,
                db_incremental_field_last_value,
            ),
            primary_keys=endpoint_config.primary_keys,
            partition_count=1,
            partition_size=1,
            partition_mode="datetime" if endpoint_config.partition_key else None,
            partition_format="week" if endpoint_config.partition_key else None,
            partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
        )

    # Fan-out endpoints and the collections Mailchimp serves without offset pagination can't be
    # expressed as a single `rest_api_resource`, so they go through the generic iterator.
    if endpoint_config.parents or endpoint_config.events or endpoint_config.pagination != "offset":
        return SourceResponse(
            name=endpoint,
            items=lambda: _get_endpoint_iterator(
                api_key,
                endpoint_config,
                resumable_source_manager,
                should_use_incremental_field,
                db_incremental_field_last_value,
                incremental_field,
            ),
            primary_keys=endpoint_config.primary_keys,
            partition_count=1,
            partition_size=1,
            partition_mode="datetime" if endpoint_config.partition_key else None,
            partition_format="week" if endpoint_config.partition_key else None,
            partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
            chunk_size=endpoint_config.chunk_size,
            chunk_size_bytes=endpoint_config.chunk_size_bytes,
        )

    dc = extract_data_center(api_key)

    config: RESTAPIConfig = {
        "client": {
            "base_url": f"https://{dc}.api.mailchimp.com/3.0",
            "auth": {
                "type": "api_key",
                "api_key": f"apikey {api_key}",
                "name": "Authorization",
                "location": "header",
            },
            "headers": {
                "Accept": "application/json",
            },
            "paginator": MailchimpPaginator(page_size=endpoint_config.page_size),
            # capture=False for the same reason as `_mailchimp_session`: account-level endpoints
            # (conversations, ecommerce orders, and the rest) return subscriber PII and free-form
            # content the name-based scrubbers can't reliably redact, so keep it out of samples.
            "session": make_tracked_session(redact_values=(api_key,), capture=False),
        },
        "resource_defaults": {
            "write_disposition": "replace",
            "endpoint": {
                "params": {
                    "count": endpoint_config.page_size,
                },
            },
        },
        "resources": [
            get_resource(
                endpoint,
                should_use_incremental_field,
                db_incremental_field_last_value,
                incremental_field,
            )
        ],
    }

    # ``lists``/``campaigns``/``reports`` all paginate by offset/count and can
    # resume by seeding the paginator with the last un-fetched offset.
    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume_config = resumable_source_manager.load_state()
        if resume_config is not None and resume_config.offset > 0:
            initial_paginator_state = {"offset": resume_config.offset}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Only persist when there's a next page to resume to — matches the
        # klaviyo/reddit_ads convention; Redis TTL handles cleanup on completion.
        if state and state.get("offset") is not None:
            resumable_source_manager.save_state(MailchimpResumeConfig(offset=int(state["offset"])))

    resource = rest_api_resource(
        config,
        team_id,
        job_id,
        db_incremental_field_last_value,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=endpoint_config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if endpoint_config.partition_key else None,
        partition_format="week" if endpoint_config.partition_key else None,
        partition_keys=[endpoint_config.partition_key] if endpoint_config.partition_key else None,
    )
