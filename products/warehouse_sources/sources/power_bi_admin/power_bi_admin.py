import dataclasses
import urllib.parse
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional

import requests
import structlog
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.power_bi_admin.settings import (
    ACTIVITY_EVENTS_ENDPOINT,
    ACTIVITY_EVENTS_RETENTION_DAYS,
    BASE_URL,
    LOGIN_BASE_URL,
    MAX_CONTINUATION_PAGES,
    MAX_ODATA_PAGES,
    POWER_BI_ADMIN_ENDPOINTS,
    SCAN_BATCH_SIZE,
    SCAN_POLL_BUDGET_SECONDS,
    SCAN_POLL_INTERVAL_SECONDS,
    TOKEN_SCOPE,
    PowerBiAdminEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    NETWORK_ERRORS,
    JobStatus,
    ResumableSourceManager,
    SourceResponse,
    make_tracked_session,
    poll_until_done,
    raise_for_retryable_status,
    raise_for_status_redacted,
    vendor_retry,
)

REQUEST_TIMEOUT_SECONDS = 120
VALIDATE_TIMEOUT_SECONDS = 30

_module_logger: FilteringBoundLogger = structlog.get_logger(__name__)

ADMIN_API_DENIED_ERROR = (
    "Power BI denied access to the admin APIs. Enable service principal access to the read-only "
    "admin APIs in the Fabric admin portal and grant the app Tenant.Read.All."
)


class PowerBiAdminScanFailedError(Exception):
    pass


class PowerBiAdminScanSubmitError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class PowerBiAdminResumeConfig:
    """Cursor for whichever endpoint the job is walking.

    Activity events walk one UTC day at a time, with `continuation_token` holding the
    mid-day cursor. Inventory endpoints walk an OData `$skip` offset. Scan endpoints keep
    `last_workspace_id`, the highest workspace id already scanned, plus the running scan and the
    last workspace id of its batch while it is polled. All live in one dataclass, and the manager
    is namespaced per endpoint so the formats never mix.
    """

    next_day: Optional[str] = None
    continuation_token: Optional[str] = None
    skip: Optional[int] = None
    last_workspace_id: Optional[str] = None
    scan_id: Optional[str] = None
    scan_batch_end: Optional[str] = None


def _coerce_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.astimezone(UTC).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            # Power BI stamps activity events as `2026-07-25T07:55:15Z`; `fromisoformat`
            # handles the trailing Z from Python 3.11 on.
            return datetime.fromisoformat(stripped).date()
        except ValueError:
            return None
    return None


def _parse_creation_time(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _normalize_activity_event(row: dict[str, Any]) -> dict[str, Any]:
    """Type `CreationTime` as a real datetime so it works as a cursor and partition key."""
    parsed = _parse_creation_time(row.get("CreationTime"))
    if parsed is not None:
        row["CreationTime"] = parsed
    return row


class PowerBiAdminClient:
    """Minimal Power BI admin API client: mints an Entra ID token, issues GETs, and submits workspace scans.

    Access tokens last about an hour, so a long sync re-mints on the first 401 rather than
    failing the job.
    """

    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        logger: FilteringBoundLogger,
        capture: bool = True,
    ) -> None:
        self._tenant_id = tenant_id.strip()
        self._client_id = client_id.strip()
        self._client_secret = client_secret
        self._logger = logger
        self._session = make_tracked_session(redact_values=(client_secret,), capture=capture)
        self._token: Optional[str] = None

    @property
    def token_url(self) -> str:
        return f"{LOGIN_BASE_URL}/{self._tenant_id}/oauth2/v2.0/token"

    def mint_token(self) -> str:
        response = self._session.post(
            self.token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "scope": TOKEN_SCOPE,
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        token = response.json().get("access_token")
        if not token:
            raise ValueError("Entra ID did not return an access token for the service principal")
        self._token = token
        return token

    def get(self, path: str, params: Optional[dict[str, str]] = None, timeout: int = REQUEST_TIMEOUT_SECONDS) -> Any:
        return self._request("GET", path, params=params, timeout=timeout)

    def post(self, path: str, params: Optional[dict[str, str]] = None, json_body: Any = None) -> Any:
        # The adapter retries only GETs. A POST that times out or gets a 5xx may still have started a
        # scan, so only a 429, which starts nothing, is retried here.
        @vendor_retry()
        def submit() -> Any:
            try:
                return self._request("POST", path, params=params, json_body=json_body, retry_rate_limits_only=True)
            except NETWORK_ERRORS as e:
                raise PowerBiAdminScanSubmitError(f"Power BI admin scan request failed: {type(e).__name__}") from e

        return submit()

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict[str, str]] = None,
        json_body: Any = None,
        timeout: int = REQUEST_TIMEOUT_SECONDS,
        retry_rate_limits_only: bool = False,
    ) -> Any:
        url = f"{BASE_URL}{path}"
        if self._token is None:
            self.mint_token()

        def _do() -> requests.Response:
            return self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=timeout,
            )

        response = _do()
        # Tokens expire mid-sync; re-mint once before treating a 401 as a real denial.
        if response.status_code == 401:
            self.mint_token()
            response = _do()

        if not response.ok:
            self._logger.error(
                f"Power BI admin API error: status={response.status_code}, body={response.text[:500]}, url={url}"
            )
            # The request URL can carry a continuation token, so neither error puts the query string in its message.
            if not retry_rate_limits_only or response.status_code == 429:
                raise_for_retryable_status(response, vendor="Power BI admin")
            raise_for_status_redacted(response)

        return response.json()


def _activity_event_pages(
    client: PowerBiAdminClient,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    start_day: date,
    end_day: date,
    resume_token: Optional[str],
) -> Iterator[list[dict[str, Any]]]:
    day = start_day
    continuation_token = resume_token

    while day <= end_day:
        pages = 0
        seen_tokens: set[str] = set()

        while True:
            if continuation_token:
                params = {"continuationToken": f"'{continuation_token}'"}
            else:
                # The API requires both bounds inside one UTC day, single-quoted.
                params = {
                    "startDateTime": f"'{day.isoformat()}T00:00:00'",
                    "endDateTime": f"'{day.isoformat()}T23:59:59'",
                }

            body = client.get("/activityevents", params=params)
            rows = body.get("activityEventEntities") or []
            continuation_token = body.get("continuationToken")
            pages += 1

            # A page can come back empty and still carry a token, so termination is
            # "token gone", never "no rows".
            if continuation_token and continuation_token in seen_tokens:
                logger.warning(f"Power BI admin: repeated continuation token for {day.isoformat()}, stopping the day")
                continuation_token = None
            elif continuation_token:
                seen_tokens.add(continuation_token)
                if pages >= MAX_CONTINUATION_PAGES:
                    logger.warning(
                        f"Power BI admin: hit the {MAX_CONTINUATION_PAGES}-page cap for {day.isoformat()}, "
                        "the rest of the day is skipped"
                    )
                    continuation_token = None

            # Stage mid-day so a heartbeat timeout resumes inside the day rather than refetching it.
            if continuation_token:
                resumable_source_manager.save_state(
                    PowerBiAdminResumeConfig(next_day=day.isoformat(), continuation_token=continuation_token)
                )
            else:
                resumable_source_manager.save_state(
                    PowerBiAdminResumeConfig(next_day=(day + timedelta(days=1)).isoformat())
                )

            if rows:
                yield [_normalize_activity_event(row) for row in rows]
            else:
                resumable_source_manager.safe_point()

            if not continuation_token:
                break

        day += timedelta(days=1)


def _odata_pages(
    client: PowerBiAdminClient,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    endpoint: str,
    start_skip: int,
) -> Iterator[list[dict[str, Any]]]:
    config = POWER_BI_ADMIN_ENDPOINTS[endpoint]
    skip = start_skip

    for page in range(MAX_ODATA_PAGES):
        params = {"$top": str(config.page_size), "$skip": str(skip), **config.params}
        body = client.get(config.path, params=params)
        rows = body.get(config.data_key) or []
        output = _flatten_children(rows, config) if config.child_key else rows
        if output:
            yield output
        else:
            resumable_source_manager.safe_point()

        if len(rows) < config.page_size:
            return

        skip += len(rows)
        resumable_source_manager.save_state(PowerBiAdminResumeConfig(skip=skip))

        if page == MAX_ODATA_PAGES - 1:
            logger.warning(f"Power BI admin: hit the {MAX_ODATA_PAGES}-page cap for {endpoint}, later rows are skipped")


def _flatten_children(parents: list[dict[str, Any]], config: PowerBiAdminEndpointConfig) -> list[dict[str, Any]]:
    assert config.child_key is not None and config.parent_id_column is not None
    return [
        {**child, config.parent_id_column: parent.get("id")}
        for parent in parents
        for child in parent.get(config.child_key) or []
    ]


def _profile_id(user: dict[str, Any]) -> str:
    profile = user.get("profile")
    return str(profile.get("id") or "") if isinstance(profile, dict) else ""


def _user_rows(users: Any, **parent: Any) -> list[dict[str, Any]]:
    return [{**user, **parent, "profile_id": _profile_id(user)} for user in users or []]


def _workspace_user_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for workspace in result.get("workspaces") or []
        for row in _user_rows(workspace.get("users"), workspace_id=workspace.get("id"))
    ]


def _dataset_user_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for workspace in result.get("workspaces") or []
        for dataset in workspace.get("datasets") or []
        for row in _user_rows(dataset.get("users"), dataset_id=dataset.get("id"), workspace_id=workspace.get("id"))
    ]


def _report_user_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for workspace in result.get("workspaces") or []
        for report in workspace.get("reports") or []
        for row in _user_rows(report.get("users"), report_id=report.get("id"), workspace_id=workspace.get("id"))
    ]


def _strip_url(value: str) -> str:
    url = urllib.parse.urlsplit(value)
    host = url.hostname or ""
    netloc = f"{host}:{url.port}" if url.port else host
    return urllib.parse.urlunsplit((url.scheme, netloc, url.path, "", ""))


def _without_credentials(instance: dict[str, Any]) -> dict[str, Any]:
    # A DirectQuery connection string and a web data source URL can hold a password or a token.
    row = {key: value for key, value in instance.items() if key != "connectionString"}
    details = row.get("connectionDetails")
    if not isinstance(details, dict):
        return row
    details = dict(details)
    if isinstance(details.get("url"), str):
        details["url"] = _strip_url(details["url"])
    # Extension data sources can put a URL in `path`; a file system path stays as it is.
    path = details.get("path")
    if isinstance(path, str) and urllib.parse.urlsplit(path).scheme in ("http", "https"):
        details["path"] = _strip_url(path)
    row["connectionDetails"] = details
    return row


def _dataset_datasource_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    # Datasets only reference data sources by id; the details are listed once per scan, and a
    # usage can point at either instance list.
    instances = {
        instance.get("datasourceId"): _without_credentials(instance)
        for key in ("datasourceInstances", "misconfiguredDatasourceInstances")
        for instance in result.get(key) or []
        if instance.get("datasourceId")
    }
    return [
        {
            **instances.get(usage.get("datasourceInstanceId"), {}),
            "datasourceInstanceId": usage.get("datasourceInstanceId"),
            "is_misconfigured": usage_key == "misconfiguredDatasourceUsages",
            "dataset_id": dataset.get("id"),
            "workspace_id": workspace.get("id"),
        }
        for workspace in result.get("workspaces") or []
        for dataset in workspace.get("datasets") or []
        for usage_key in ("datasourceUsages", "misconfiguredDatasourceUsages")
        for usage in dataset.get(usage_key) or []
        if usage.get("datasourceInstanceId")
    ]


SCAN_ROW_EXTRACTORS: dict[str, Callable[[dict[str, Any]], list[dict[str, Any]]]] = {
    "workspace_users": _workspace_user_rows,
    "dataset_users": _dataset_user_rows,
    "report_users": _report_user_rows,
    "dataset_datasources": _dataset_datasource_rows,
}


def _scan_status(client: PowerBiAdminClient, scan_id: str) -> JobStatus[None]:
    body = client.get(f"/workspaces/scanStatus/{scan_id}")
    status = body.get("status") or ""
    error = body.get("error") or {}
    message = f"{status}: {error.get('code')} {error.get('message')}" if error else status
    return JobStatus(done=status == "Succeeded", failed=status == "Failed", message=message)


def _wait_for_scan(
    client: PowerBiAdminClient,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    scan_id: str,
) -> dict[str, Any]:
    poll_until_done(
        lambda: _scan_status(client, scan_id),
        interval=SCAN_POLL_INTERVAL_SECONDS,
        budget_seconds=SCAN_POLL_BUDGET_SECONDS,
        # Every earlier batch is yielded and the staged state holds this scan, so a run handed to
        # another worker here polls the same scan instead of starting a second one.
        safe_point=resumable_source_manager.safe_point,
        failed_error=lambda status: PowerBiAdminScanFailedError(
            f"Power BI admin workspace scan {scan_id} failed ({status.message})"
        ),
        timeout_error=lambda status: PowerBiAdminScanFailedError(
            f"Power BI admin workspace scan {scan_id} did not finish within "
            f"{SCAN_POLL_BUDGET_SECONDS // 60} minutes ({status.message or 'pending'})"
        ),
    )
    return client.get(f"/workspaces/scanResult/{scan_id}")


def _resumed_scan(
    client: PowerBiAdminClient,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    scan_id: str,
) -> Optional[dict[str, Any]]:
    try:
        return _wait_for_scan(client, resumable_source_manager, scan_id)
    except PowerBiAdminScanFailedError as e:
        logger.warning(f"Power BI admin: the resumed workspace scan failed, scanning its batch again: {e}")
    except requests.HTTPError as e:
        # Scan results expire, so an old scan id can be gone.
        if e.response is None or e.response.status_code != 404:
            raise
        logger.warning(f"Power BI admin: the resumed workspace scan {scan_id} is gone, scanning its batch again")
    return None


def _scan_pages(
    client: PowerBiAdminClient,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    endpoint: str,
    resume: Optional[PowerBiAdminResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    config = POWER_BI_ADMIN_ENDPOINTS[endpoint]
    extract_rows = SCAN_ROW_EXTRACTORS[endpoint]
    last_workspace_id = resume.last_workspace_id if resume is not None else None

    if resume is not None and resume.scan_id and resume.scan_batch_end:
        result = _resumed_scan(client, logger, resumable_source_manager, resume.scan_id)
        if result is not None:
            last_workspace_id = resume.scan_batch_end
            rows = extract_rows(result)
            resumable_source_manager.save_state(PowerBiAdminResumeConfig(last_workspace_id=last_workspace_id))
            if rows:
                yield rows
            else:
                resumable_source_manager.safe_point()

    # The workspace list has no documented order, so sort it: the cursor is then a workspace id,
    # and workspaces created or deleted between attempts cannot shift a resumed walk.
    # Without filters the list holds every workspace, like the `groups` table.
    workspaces = client.get("/workspaces/modified") or []
    resumable_source_manager.safe_point()
    workspace_ids = sorted({str(workspace["id"]) for workspace in workspaces if workspace.get("id")})
    if last_workspace_id is not None:
        workspace_ids = [workspace_id for workspace_id in workspace_ids if workspace_id > last_workspace_id]

    for start in range(0, len(workspace_ids), SCAN_BATCH_SIZE):
        batch = workspace_ids[start : start + SCAN_BATCH_SIZE]
        scan_id = client.post(config.path, params=config.scan_params, json_body={"workspaces": batch})["id"]
        resumable_source_manager.save_state(
            PowerBiAdminResumeConfig(last_workspace_id=last_workspace_id, scan_id=scan_id, scan_batch_end=batch[-1])
        )
        rows = extract_rows(_wait_for_scan(client, resumable_source_manager, scan_id))

        last_workspace_id = batch[-1]
        resumable_source_manager.save_state(PowerBiAdminResumeConfig(last_workspace_id=last_workspace_id))
        if rows:
            yield rows
        else:
            resumable_source_manager.safe_point()


def _single_page(client: PowerBiAdminClient, endpoint: str) -> Iterator[list[dict[str, Any]]]:
    config = POWER_BI_ADMIN_ENDPOINTS[endpoint]
    body = client.get(config.path)
    rows = body.get(config.data_key) or []
    if rows:
        yield rows


@dataclasses.dataclass(frozen=True)
class _ActivityEventWindow:
    """Result of resolving the activity-events sync window: which UTC days to
    walk and, if resuming mid-day, the continuation token to restart from."""

    start_day: date
    end_day: date
    resume_token: Optional[str]


def _activity_event_window(
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
    resume: Optional[PowerBiAdminResumeConfig],
    logger: FilteringBoundLogger,
) -> _ActivityEventWindow:
    today = datetime.now(UTC).date()
    earliest = today - timedelta(days=ACTIVITY_EVENTS_RETENTION_DAYS - 1)
    start = earliest

    if should_use_incremental_field:
        last_value = _coerce_date(db_incremental_field_last_value)
        if last_value is not None:
            # Restart at the watermark's own day, not the day after: a day is only fully
            # fetched once we move past it, and merge dedupes on `Id`. This also means the
            # order of events inside a day never matters.
            start = max(start, last_value)

    resume_token: Optional[str] = None
    if resume is not None:
        resumed = _coerce_date(resume.next_day)
        if resumed is not None:
            start = max(resumed, earliest)
            # A mid-day token is only valid for the day it was issued against.
            if resumed >= earliest:
                resume_token = resume.continuation_token
            logger.debug(f"Power BI admin: resuming activity events from {start.isoformat()}")

    return _ActivityEventWindow(start_day=start, end_day=today, resume_token=resume_token)


def _get_rows(
    tenant_id: str,
    client_id: str,
    client_secret: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    config = POWER_BI_ADMIN_ENDPOINTS[endpoint]
    client = PowerBiAdminClient(tenant_id, client_id, client_secret, logger, capture=config.capture_samples)
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    if endpoint == ACTIVITY_EVENTS_ENDPOINT:
        window = _activity_event_window(should_use_incremental_field, db_incremental_field_last_value, resume, logger)
        yield from _activity_event_pages(
            client, logger, resumable_source_manager, window.start_day, window.end_day, window.resume_token
        )
        return

    if not config.supports_odata_paging:
        yield from _single_page(client, endpoint)
        return

    if config.scan_params:
        yield from _scan_pages(client, logger, resumable_source_manager, endpoint, resume)
        return

    start_skip = resume.skip if resume is not None and resume.skip is not None else 0
    yield from _odata_pages(client, logger, resumable_source_manager, endpoint, start_skip)


def power_bi_admin_source(
    tenant_id: str,
    client_id: str,
    client_secret: str,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[PowerBiAdminResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    config = POWER_BI_ADMIN_ENDPOINTS[endpoint]
    has_datetime_partition = config.partition_key is not None

    return SourceResponse(
        name=endpoint,
        items=lambda: _get_rows(
            tenant_id=tenant_id,
            client_id=client_id,
            client_secret=client_secret,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=config.primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if has_datetime_partition else None,
        partition_format="month" if has_datetime_partition else None,
        partition_keys=[config.partition_key] if config.partition_key is not None else None,
        # Days are walked oldest-first, and each day is refetched from its start, so the
        # watermark only ever moves forward.
        sort_mode="asc",
        # A scan table's last cursor skips every workspace, so a retry after a finished walk must start again.
        on_complete=resumable_source_manager.clear_state if config.scan_params else None,
    )


def validate_credentials(
    tenant_id: str,
    client_id: str,
    client_secret: str,
) -> tuple[bool, Optional[str]]:
    if not tenant_id.strip():
        return False, "Enter the directory (tenant) ID of your Entra ID tenant."

    client = PowerBiAdminClient(tenant_id, client_id, client_secret, _module_logger)

    try:
        client.mint_token()
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status in (400, 401):
            return (
                False,
                "Entra ID rejected the service principal. Check the tenant ID, application (client) ID, "
                "and client secret.",
            )
        return False, f"Could not get a token from Entra ID (status {status})."
    except Exception as e:
        return False, f"Could not reach Entra ID ({e}). Please retry."

    try:
        client.get("/groups", params={"$top": "1"}, timeout=VALIDATE_TIMEOUT_SECONDS)
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        # Every table here needs the same tenant-wide admin grant, so a denial is a blocking
        # misconfiguration rather than one missing per-table scope.
        if status in (401, 403):
            return False, ADMIN_API_DENIED_ERROR
        return False, f"The Power BI admin API returned an unexpected status ({status})."
    except Exception as e:
        return False, f"Could not reach the Power BI admin API ({e}). Please retry."

    return True, None
