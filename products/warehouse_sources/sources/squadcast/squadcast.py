import time
import dataclasses
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar, Literal, Optional
from urllib.parse import urlencode

import requests
from structlog.types import FilteringBoundLogger
from tenacity import retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceCursorManager,
    SourceResponse,
    format_datetime,
    frozen,
    make_tracked_session,
    retry_with_deadline,
)
from products.warehouse_sources.sources.squadcast.settings import SQUADCAST_ENDPOINTS, SquadcastEndpointConfig


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class RegionHosts:
    auth_host: str
    api_host: str


# Squadcast is region-sharded: a US account's refresh token only works against the US hosts and
# vice versa, so the user picks the region in the source form.
REGION_HOSTS: dict[str, RegionHosts] = {
    "us": RegionHosts(auth_host="https://auth.squadcast.com", api_host="https://api.squadcast.com"),
    "eu": RegionHosts(auth_host="https://auth.eu.squadcast.com", api_host="https://api.eu.squadcast.com"),
}

PAGE_SIZE = 100

# The postmortem list endpoint requires a `limit` and exposes no offset/page param, so we ask for
# a generous window and warn if the reported total exceeds what came back.
POSTMORTEM_LIMIT = 1000

# The incident export requires a start/end window; chunking it bounds each response's size on
# accounts with years of history and gives us natural resume checkpoints.
INCIDENT_EXPORT_WINDOW_DAYS = 30

# The audit log list requires a `startDate`/`endDate` window; chunking it bounds how deep each
# window pages and gives natural resume checkpoints.
AUDIT_LOG_WINDOW_DAYS = 90

# How far past now the schedule override window reaches, so planned overrides are synced too.
OVERRIDE_LOOKAHEAD_DAYS = 365

# Bounds the override pages read for one schedule (PAGE_SIZE overrides each).
MAX_OVERRIDE_PAGES_PER_SCHEDULE = 100

# Incremental runs of the incident child fan-outs read again the incidents created this long before
# the stored cursor, because notes and responders are added while an incident is open.
INCIDENT_CHILD_LOOKBACK_DAYS = 30

_EARLIEST = datetime.min.replace(tzinfo=UTC)

# Window start used on full refresh / first sync (predates Squadcast's launch).
FULL_REFRESH_START = datetime(2015, 1, 1, tzinfo=UTC)

# Retry/throttle settings kept near the top for easy tuning.
RETRY_ATTEMPTS = 5
REQUEST_TIMEOUT_SECONDS = 60

# Re-exchange the refresh token this many seconds before the access token's `expires_at`.
TOKEN_REFRESH_LEEWAY_SECONDS = 120


@frozen
class SquadcastIncidentChildrenCursor:
    """The end of the incident creation range that the last incremental run of an incident child table read.

    Incidents with no notes or responders yield no rows, so the row watermark cannot record that
    they were read. Without this cursor a quiet table would read all history on every sync.
    """

    cursor_kind: ClassVar[str] = "squadcast_incident_children"
    read_until: str


class SquadcastRetryableError(Exception):
    pass


class SquadcastAuthError(Exception):
    """Raised when the refresh token exchange is rejected — a permanent credential failure."""


@dataclasses.dataclass(frozen=False)
class SquadcastResumeConfig:
    # Bookmark of the team currently being processed (fan-out endpoints). A stable team-ID
    # bookmark rather than a positional index, so teams added/removed between a crash and the
    # retry can't resume us into the wrong team. None for org-level endpoints.
    team_id: str | None = None
    # Position within the bookmarked team: an offset, a page cursor, or an ISO window start,
    # depending on the endpoint's pagination style. None means "start the team from the top".
    cursor: str | None = None
    # Incident fan-out: the creation time (full precision) and id of the last incident whose
    # child rows were yielded. A resume skips the window's incidents up to and including it.
    incident_created_at: str | None = None
    incident_id: str | None = None
    # Schedule fan-out: the schedule to continue on the bookmarked schedules page, and the child page
    # cursor to continue it from. A None child cursor means that schedule is complete.
    schedule_id: str | None = None
    child_cursor: str | None = None


def _hosts_for_region(region: str | None) -> RegionHosts:
    return REGION_HOSTS.get((region or "us").lower(), REGION_HOSTS["us"])


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC)


def _error_message(response: requests.Response) -> str:
    try:
        return response.json().get("meta", {}).get("error_message") or response.text
    except Exception:
        return response.text


class SquadcastClient:
    """Minimal Squadcast API client that exchanges the long-lived refresh token for a short-lived
    bearer access token and transparently re-exchanges it before expiry."""

    def __init__(self, refresh_token: str, region: str | None, logger: FilteringBoundLogger) -> None:
        hosts = _hosts_for_region(region)
        self._auth_host = hosts.auth_host
        self.api_host = hosts.api_host
        self._refresh_token = refresh_token
        self._logger = logger
        # Sessions are reused across requests so urllib3 keeps the connection alive. The refresh
        # token is masked in logs/samples, and redirects are disabled so credentialed headers
        # can't be replayed to a redirect target. Both sessions set `capture=False`: the token
        # exchange response carries the minted tokens, and the API responses carry arbitrary
        # customer-authored operational data (incident descriptions, logs, postmortems, runbook
        # steps) the name-based scrubbers can't recognise, so neither belongs in HTTP samples.
        self._session = make_tracked_session(redact_values=(refresh_token,), allow_redirects=False, capture=False)
        self._auth_session = make_tracked_session(redact_values=(refresh_token,), allow_redirects=False, capture=False)
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0

    def _get_access_token(self) -> str:
        now = time.time()
        if self._access_token is None or now >= self._token_expires_at - TOKEN_REFRESH_LEEWAY_SECONDS:
            response = self._auth_session.get(
                f"{self._auth_host}/oauth/access-token",
                headers={"X-Refresh-Token": self._refresh_token},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise SquadcastRetryableError(
                    f"Squadcast auth error (retryable): status={response.status_code}, host={self._auth_host}"
                )
            if not response.ok:
                raise SquadcastAuthError(
                    f"Squadcast refresh token was rejected (status={response.status_code}): {_error_message(response)}"
                )

            data = response.json().get("data", {})
            access_token = data.get("access_token")
            if not access_token:
                raise SquadcastAuthError("Squadcast token exchange succeeded but returned no access token")

            self._access_token = access_token
            # `expires_at` is a unix timestamp; fall back to a conservative 10 minutes if absent.
            self._token_expires_at = float(data.get("expires_at") or (now + 600))

        assert self._access_token is not None
        return self._access_token

    @retry_with_deadline(
        retry=retry_if_exception_type((SquadcastRetryableError, requests.ReadTimeout, requests.ConnectionError)),
        stop=stop_after_attempt(RETRY_ATTEMPTS),
        wait=wait_exponential_jitter(initial=1, max=30),
        reraise=True,
    )
    def get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        url = f"{self.api_host}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"

        response = self._session.get(
            url,
            headers={"Authorization": f"Bearer {self._get_access_token()}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

        if response.status_code == 429 or response.status_code >= 500:
            raise SquadcastRetryableError(f"Squadcast API error (retryable): status={response.status_code}, url={url}")

        if not response.ok:
            self._logger.error(f"Squadcast API error: status={response.status_code}, body={response.text}, url={url}")
            response.raise_for_status()

        return response.json()


# Elements are unvalidated upstream JSON, so this is honestly `list[Any]` — `_prepare_rows`
# guards against non-dict elements at runtime.
def _extract_rows(data: Any, envelope: tuple[str, ...]) -> list[Any]:
    current = data
    for key in envelope:
        if not isinstance(current, dict):
            return []
        current = current.get(key)
    return current if isinstance(current, list) else []


def _prepare_rows(rows: list[Any], config: SquadcastEndpointConfig, team_id: str | None = None) -> list[Any]:
    """Drop credential-bearing fields (live keys must never land in warehouse tables) and stamp
    the owning team onto fan-out rows — most Squadcast payloads don't carry it."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        for sensitive_field in config.sensitive_fields:
            row.pop(sensitive_field, None)
        if team_id is not None and "team_id" not in row:
            row["team_id"] = team_id
    return rows


def _iter_offset_pages(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    start_cursor: str | None,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    offset = int(start_cursor) if start_cursor else 0
    while True:
        assert config.team_param is not None
        data = client.get(config.path, {config.team_param: team_id, "offset": offset, "limit": PAGE_SIZE})
        rows = _extract_rows(data, config.envelope)
        if not rows:
            break

        yield _prepare_rows(rows, config, team_id)

        if len(rows) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
        # Save AFTER yielding so a crash re-fetches the last page; merge dedupes on primary key.
        resumable_source_manager.save_state(SquadcastResumeConfig(team_id=team_id, cursor=str(offset)))


def _iter_cursor_pages(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    start_cursor: str | None,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    cursor = start_cursor
    while True:
        assert config.team_param is not None
        params: dict[str, Any] = {config.team_param: team_id, "pageSize": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor

        data = client.get(config.path, params)
        rows = _extract_rows(data, config.envelope)
        page_info = data.get("pageInfo", {}) if isinstance(data, dict) else {}
        next_cursor = page_info.get("nextCursor") if page_info.get("hasNext") else None

        if rows:
            yield _prepare_rows(rows, config, team_id)

        if not next_cursor:
            break
        cursor = next_cursor
        resumable_source_manager.save_state(SquadcastResumeConfig(team_id=team_id, cursor=cursor))


def _export_window_start(start_cursor: str | None, db_incremental_field_last_value: Any) -> datetime:
    if start_cursor:
        return _parse_datetime(start_cursor)
    if db_incremental_field_last_value is not None:
        return _parse_datetime(db_incremental_field_last_value)
    return FULL_REFRESH_START


def _get_incident_export_rows(
    client: SquadcastClient,
    team_id: str,
    window_start: datetime,
    window_end: datetime,
    extra_params: tuple[tuple[str, str], ...] = (),
) -> list[Any]:
    data = client.get(
        SQUADCAST_ENDPOINTS["incidents"].path,
        {
            "owner_id": team_id,
            "type": "json",
            "start_time": format_datetime(window_start),
            "end_time": format_datetime(window_end),
            **dict(extra_params),
        },
    )

    # The JSON export's envelope isn't documented; accept both a bare list and the
    # `{"data": [...]}` / `{"incidents": [...]}` wrappers used elsewhere in the API.
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    return _extract_rows(data, ("data",)) or _extract_rows(data, ("incidents",))


def _iter_incident_export_windows(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    start_cursor: str | None,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    window_start = _export_window_start(start_cursor, db_incremental_field_last_value)

    now = datetime.now(UTC)
    while window_start < now:
        window_end = min(window_start + timedelta(days=INCIDENT_EXPORT_WINDOW_DAYS), now)
        rows = _get_incident_export_rows(client, team_id, window_start, window_end)

        if rows:
            yield _prepare_rows(rows, config, team_id)

        window_start = window_end
        if window_start < now:
            resumable_source_manager.save_state(
                SquadcastResumeConfig(team_id=team_id, cursor=format_datetime(window_start))
            )


def _incident_sort_key(incident: dict[str, Any]) -> tuple[datetime, str]:
    value = incident.get("created_at")
    created_at = _EARLIEST
    if value is not None:
        try:
            created_at = _parse_datetime(value)
        except (TypeError, ValueError):
            pass
    return created_at, str(incident.get("id"))


def _iter_incident_children(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    resume: SquadcastResumeConfig | None,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
    read_from: datetime,
) -> Iterator[list[dict[str, Any]]]:
    window_start = _parse_datetime(resume.cursor) if resume is not None and resume.cursor else read_from
    resume_key: tuple[datetime, str] | None = None
    if resume is not None and resume.incident_created_at and resume.incident_id is not None:
        resume_key = (_parse_datetime(resume.incident_created_at), resume.incident_id)

    read_any = False
    now = datetime.now(UTC)
    while window_start < now:
        window_end = min(window_start + timedelta(days=INCIDENT_EXPORT_WINDOW_DAYS), now)
        window_cursor = format_datetime(window_start)
        if resume_key is None:
            resumable_source_manager.save_state(SquadcastResumeConfig(team_id=team_id, cursor=window_cursor))

        incidents = _get_incident_export_rows(client, team_id, window_start, window_end, config.export_filters)
        if not incidents:
            resumable_source_manager.safe_point()

        # The export order is not documented. Read in (creation time, id) order, so the staged key
        # covers exactly the incidents read before it. An incident that the export filter only
        # starts to return after it was passed is missed, as in a run with no resume.
        for incident in sorted(incidents, key=_incident_sort_key):
            incident_id = incident.get("id")
            if not incident_id:
                continue
            key = _incident_sort_key(incident)
            if resume_key is not None and key <= resume_key:
                continue

            try:
                rows = _extract_rows(client.get(config.path.format(incident_id=incident_id)), config.envelope)
                read_any = True
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else None
                # A 403 before any child read of the team succeeds means the role can't read this
                # data for the team, so the caller skips the team instead of one request per incident.
                if status == 403 and not read_any:
                    raise
                # 404: the incident was deleted after the export. 403: the role can't read this incident.
                if exc.response is not None and exc.response.status_code in (403, 404):
                    logger.warning(
                        f"Squadcast: cannot read '{config.path}' of incident {incident_id} for team {team_id} "
                        f"(status={exc.response.status_code}), skipping"
                    )
                    rows = []
                else:
                    raise

            for row in rows:
                if isinstance(row, dict):
                    row.setdefault("incident_id", incident_id)
                    row["incident_created_at"] = incident.get("created_at")

            # A full refresh appends the rows of a resumed run, so the staged key must mark this
            # incident as read before its rows are yielded.
            resumable_source_manager.save_state(
                SquadcastResumeConfig(
                    team_id=team_id, cursor=window_cursor, incident_created_at=key[0].isoformat(), incident_id=key[1]
                )
            )
            if rows:
                yield _prepare_rows(rows, config, team_id)
            else:
                resumable_source_manager.safe_point()

        resume_key = None
        window_start = window_end


def _get_postmortem_rows(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    logger: FilteringBoundLogger,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    window_start = (
        _parse_datetime(db_incremental_field_last_value)
        if db_incremental_field_last_value is not None
        else FULL_REFRESH_START
    )
    assert config.team_param is not None
    data = client.get(
        config.path,
        {
            config.team_param: team_id,
            "fromDate": format_datetime(window_start),
            "toDate": format_datetime(datetime.now(UTC)),
            "limit": POSTMORTEM_LIMIT,
        },
    )

    rows: list[dict[str, Any]] = []
    total_count: Optional[int] = None
    for item in _extract_rows(data, ("data",)):
        rows.extend(row for row in item.get("result") or [] if isinstance(row, dict))
        for counter in item.get("total_count") or []:
            if isinstance(counter, dict) and counter.get("count") is not None:
                total_count = counter["count"]

    # The endpoint requires `limit` and has no offset param, so an unusually large backlog
    # can't be paged through — surface the truncation instead of hiding it.
    if total_count is not None and total_count > len(rows):
        logger.warning(
            f"Squadcast: postmortems for team {team_id} truncated ({len(rows)} of {total_count}); "
            f"the API exposes no pagination beyond limit={POSTMORTEM_LIMIT}"
        )

    if rows:
        yield _prepare_rows(rows, config, team_id)


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class ChildPage:
    rows: list[Any]
    next_cursor: str | None


def _iter_schedule_child_pages(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    schedule_id: Any,
    start_cursor: str | None,
    logger: FilteringBoundLogger,
) -> Iterator[ChildPage]:
    path = config.path.format(schedule_id=schedule_id)
    if config.pagination != "schedule_overrides":
        yield ChildPage(rows=_extract_rows(client.get(path), config.envelope), next_cursor=None)
        return

    # The required window filters on when an override applies. It spans all history plus a
    # look-ahead, so overrides planned for coming shifts are synced too.
    window = {
        "startTime": format_datetime(FULL_REFRESH_START),
        "endTime": format_datetime(datetime.now(UTC) + timedelta(days=OVERRIDE_LOOKAHEAD_DAYS)),
    }
    cursor = start_cursor
    for _ in range(MAX_OVERRIDE_PAGES_PER_SCHEDULE):
        params: dict[str, Any] = {**window, "pageSize": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor
        data = client.get(path, params)
        page_info = data.get("pageInfo", {}) if isinstance(data, dict) else {}
        cursor = page_info.get("nextCursor") if page_info.get("hasNext") else None
        yield ChildPage(rows=_extract_rows(data, config.envelope), next_cursor=cursor)
        if not cursor:
            return
    logger.warning(
        f"Squadcast: overrides of schedule {schedule_id} stopped at {MAX_OVERRIDE_PAGES_PER_SCHEDULE} pages; "
        "results may be truncated"
    )


def _iter_schedule_children(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    resume: SquadcastResumeConfig | None,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    schedules_config = SQUADCAST_ENDPOINTS["schedules"]
    assert schedules_config.team_param is not None
    cursor = resume.cursor if resume is not None else None
    resume_schedule_id = resume.schedule_id if resume is not None else None
    resume_child_cursor = resume.child_cursor if resume is not None else None
    while True:
        params: dict[str, Any] = {schedules_config.team_param: team_id, "pageSize": PAGE_SIZE}
        if cursor:
            params["cursor"] = cursor

        data = client.get(schedules_config.path, params)
        page_info = data.get("pageInfo", {}) if isinstance(data, dict) else {}
        next_cursor = page_info.get("nextCursor") if page_info.get("hasNext") else None

        schedule_ids = [
            schedule["id"]
            for schedule in _extract_rows(data, schedules_config.envelope)
            if isinstance(schedule, dict) and schedule.get("id") is not None
        ]
        # A full refresh appends the rows of a resumed run, so continue after the rows already
        # yielded. If the bookmarked schedule is gone, re-read the whole page.
        start_index, child_cursor = 0, None
        positions = [str(schedule_id) for schedule_id in schedule_ids]
        if resume_schedule_id is not None and resume_schedule_id in positions:
            start_index = positions.index(resume_schedule_id)
            if resume_child_cursor is None:
                start_index += 1
            else:
                child_cursor = resume_child_cursor
        else:
            resumable_source_manager.save_state(SquadcastResumeConfig(team_id=team_id, cursor=cursor))
        resume_schedule_id = resume_child_cursor = None

        for schedule_id in schedule_ids[start_index:]:
            try:
                for page in _iter_schedule_child_pages(client, config, schedule_id, child_cursor, logger):
                    for row in page.rows:
                        if isinstance(row, dict):
                            row.setdefault("scheduleID", schedule_id)

                    resumable_source_manager.save_state(
                        SquadcastResumeConfig(
                            team_id=team_id, cursor=cursor, schedule_id=str(schedule_id), child_cursor=page.next_cursor
                        )
                    )
                    if page.rows:
                        yield _prepare_rows(page.rows, config, team_id)
                    else:
                        resumable_source_manager.safe_point()
            except requests.HTTPError as exc:
                # 404: the schedule was deleted after the list request. 403: the role can't read this
                # schedule. Either way skip only this schedule, so the team's other schedules still sync.
                if exc.response is not None and exc.response.status_code in (403, 404):
                    logger.warning(
                        f"Squadcast: cannot read '{config.path}' of schedule {schedule_id} for team {team_id} "
                        f"(status={exc.response.status_code}), skipping"
                    )
                    resumable_source_manager.save_state(
                        SquadcastResumeConfig(team_id=team_id, cursor=cursor, schedule_id=str(schedule_id))
                    )
                    resumable_source_manager.safe_point()
                else:
                    raise
            child_cursor = None

        if not next_cursor:
            break
        cursor = next_cursor


@dataclasses.dataclass(frozen=True, kw_only=True, slots=True)
class AuditLogPage:
    rows: list[Any]
    total_count: int | None


def _get_audit_log_page(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    window_start: date,
    window_end: date,
    page_number: int,
) -> AuditLogPage:
    data = client.get(
        config.path,
        {
            "startDate": window_start.isoformat(),
            "endDate": window_end.isoformat(),
            "pageNumber": page_number,
            "pageSize": PAGE_SIZE,
        },
    )
    metadata = data.get("metadata") if isinstance(data, dict) else None
    total_count = metadata.get("totalCount") if isinstance(metadata, dict) else None
    return AuditLogPage(
        rows=_extract_rows(data, config.envelope),
        total_count=total_count if isinstance(total_count, int) else None,
    )


def _row_ids(rows: list[Any]) -> list[Any]:
    return [row.get("id") for row in rows if isinstance(row, dict)]


def _iter_audit_log_windows(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None and resume.cursor:
        window_start = date.fromisoformat(resume.cursor)
    elif db_incremental_field_last_value is not None:
        window_start = _parse_datetime(db_incremental_field_last_value).date()
    else:
        window_start = FULL_REFRESH_START.date()

    today = datetime.now(UTC).date()
    window_start = min(window_start, today)
    while True:
        window_end = min(window_start + timedelta(days=AUDIT_LOG_WINDOW_DAYS), today)
        is_last_window = window_end >= today

        page_number = 1
        rows_seen = 0
        total_count: int | None = None
        first_page_ids: list[Any] = []
        while True:
            page = _get_audit_log_page(client, config, window_start, window_end, page_number)
            rows = page.rows
            if page_number == 1:
                total_count = page.total_count
                first_page_ids = _row_ids(rows)
            rows_seen += len(rows)
            is_last_page = len(rows) < PAGE_SIZE or (total_count is not None and rows_seen >= total_count)

            # The docs don't say whether `pageNumber` starts at 0 or 1. We page from 1, so a
            # shortfall against `totalCount` means the API is 0-based and page 0 is still unread.
            if is_last_page and total_count is not None and rows_seen < total_count:
                page_zero = _get_audit_log_page(client, config, window_start, window_end, 0).rows
                if _row_ids(page_zero) != first_page_ids:
                    rows = rows + page_zero
                else:
                    logger.warning(
                        f"Squadcast: audit logs from {window_start} to {window_end} returned {rows_seen} "
                        f"of {total_count} rows; results may be truncated"
                    )

            if is_last_page and not is_last_window:
                resumable_source_manager.save_state(SquadcastResumeConfig(cursor=window_end.isoformat()))

            if rows:
                yield _prepare_rows(rows, config)
            else:
                resumable_source_manager.safe_point()

            if is_last_page:
                break
            page_number += 1

        if is_last_window:
            break
        window_start = window_end


def _iter_team_rows(
    client: SquadcastClient,
    config: SquadcastEndpointConfig,
    team_id: str,
    start_cursor: str | None,
    resume: SquadcastResumeConfig | None,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
    db_incremental_field_last_value: Any,
    incident_children_read_from: datetime = FULL_REFRESH_START,
) -> Iterator[list[dict[str, Any]]]:
    if config.pagination == "offset":
        yield from _iter_offset_pages(client, config, team_id, start_cursor, resumable_source_manager)
    elif config.pagination == "cursor":
        yield from _iter_cursor_pages(client, config, team_id, start_cursor, resumable_source_manager)
    elif config.pagination == "incident_export":
        yield from _iter_incident_export_windows(
            client, config, team_id, start_cursor, resumable_source_manager, db_incremental_field_last_value
        )
    elif config.pagination == "postmortems":
        yield from _get_postmortem_rows(client, config, team_id, logger, db_incremental_field_last_value)
    elif config.pagination in ("schedule_rotations", "schedule_overrides"):
        yield from _iter_schedule_children(client, config, team_id, resume, logger, resumable_source_manager)
    elif config.pagination == "incident_children":
        yield from _iter_incident_children(
            client, config, team_id, resume, logger, resumable_source_manager, incident_children_read_from
        )
    else:
        assert config.team_param is not None
        data = client.get(config.path, {config.team_param: team_id})
        rows = _extract_rows(data, config.envelope)

        # See settings.py: escalation policies and squads aren't paginated client-side, so check
        # the reported total or next-page flag for silent truncation.
        if isinstance(data, dict):
            total_count = data.get("meta", {}).get("total_count")
            has_next = bool((data.get("pageInfo") or {}).get("hasNext"))
            if has_next or (total_count is not None and total_count > len(rows)):
                logger.warning(
                    f"Squadcast: endpoint '{config.path}' for team {team_id} returned {len(rows)} "
                    f"of {total_count if total_count is not None else 'more'} rows; results may be truncated"
                )

        if rows:
            yield _prepare_rows(rows, config, team_id)


def get_rows(
    refresh_token: str,
    region: str | None,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    cursor_manager: SourceCursorManager[SquadcastIncidentChildrenCursor] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    config = SQUADCAST_ENDPOINTS[endpoint]
    client = SquadcastClient(refresh_token, region, logger)
    last_value = db_incremental_field_last_value if should_use_incremental_field else None

    incident_children_read_from = FULL_REFRESH_START
    if cursor_manager is not None:
        stored = cursor_manager.load()
        if stored is not None:
            incident_children_read_from = max(
                _parse_datetime(stored.read_until) - timedelta(days=INCIDENT_CHILD_LOOKBACK_DAYS), FULL_REFRESH_START
            )
        # The pipeline stores a staged cursor only after the run's rows are written, so staging it
        # before the read is safe.
        cursor_manager.stage(SquadcastIncidentChildrenCursor(read_until=datetime.now(UTC).isoformat()))

    if config.pagination == "audit_logs":
        yield from _iter_audit_log_windows(client, config, logger, resumable_source_manager, last_value)
        return

    if config.team_param is None:
        data = client.get(config.path)
        rows = _extract_rows(data, config.envelope)
        if rows:
            yield _prepare_rows(rows, config)
        return

    team_ids = [str(team["id"]) for team in _extract_rows(client.get("/v3/teams"), ("data",)) if team.get("id")]

    # Resolve the saved team-ID bookmark to the slice of teams still to process. If the
    # bookmarked team no longer exists, start over from the first team — merge dedupes the
    # re-pulled rows on the primary key. `resume_cursor` is consumed by the first team only.
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    remaining = team_ids
    resume_cursor: str | None = None
    resume_state: SquadcastResumeConfig | None = None
    if resume is not None and resume.team_id is not None and resume.team_id in team_ids:
        remaining = team_ids[team_ids.index(resume.team_id) :]
        resume_cursor = resume.cursor
        resume_state = resume
        logger.debug(f"Squadcast: resuming {endpoint} from team {resume.team_id}, cursor={resume_cursor}")

    for index, team_id in enumerate(remaining):
        start_cursor, start_state = resume_cursor, resume_state
        resume_cursor, resume_state = None, None  # only the resumed-into team uses the saved cursor

        try:
            yield from _iter_team_rows(
                client,
                config,
                team_id,
                start_cursor,
                start_state,
                logger,
                resumable_source_manager,
                last_value,
                incident_children_read_from,
            )
        except requests.HTTPError as exc:
            # The connecting user's role may not grant access to every team. Skip teams we
            # can't read rather than failing the whole sync. Any other HTTP error re-raises.
            if exc.response is not None and exc.response.status_code in (403, 404):
                logger.warning(
                    f"Squadcast: no access to team {team_id} for endpoint '{endpoint}' "
                    f"(status={exc.response.status_code}), skipping"
                )
            else:
                raise

        # Advance the bookmark to the next team so a crash between teams resumes correctly.
        if index + 1 < len(remaining):
            resumable_source_manager.save_state(SquadcastResumeConfig(team_id=remaining[index + 1], cursor=None))


def squadcast_source(
    refresh_token: str,
    region: str | None,
    endpoint: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[SquadcastResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    cursor_manager: SourceCursorManager[SquadcastIncidentChildrenCursor] | None = None,
) -> SourceResponse:
    config = SQUADCAST_ENDPOINTS[endpoint]
    sort_mode: Literal["asc", "desc"] | None = "desc" if config.incremental_fields else "asc"
    if config.pagination == "incident_children":
        # Rows follow each team's incidents in creation order, not one ordered series.
        sort_mode = None

    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            refresh_token=refresh_token,
            region=region,
            endpoint=endpoint,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            cursor_manager=cursor_manager,
        ),
        primary_keys=list(config.primary_keys),
        # Incremental endpoints fan out over teams, so rows are not globally ordered by the
        # incremental field; "desc" makes the pipeline persist the watermark only after the
        # whole job completes instead of checkpointing a possibly-unsafe per-batch maximum.
        sort_mode=sort_mode,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
    )


def validate_credentials(
    refresh_token: str, region: str | None, endpoint: Optional[str] = None
) -> tuple[bool, int, str | None]:  # nosemgrep: tuple-return-prefer-dataclass -- pre-existing, file moved
    """Exchange the refresh token, then probe a cheap list endpoint.

    Returns ``(ok, status_code, error_message)``. ``status_code`` is 0 on transport failure.
    The caller decides how to treat 403 (valid token, missing access for the probed endpoint).
    """
    hosts = _hosts_for_region(region)
    # Same credential hardening as SquadcastClient: mask the refresh token, never follow
    # redirects with credentialed headers, and keep both the token exchange and the API probe
    # out of sample capture — the probe response body carries customer operational data.
    session = make_tracked_session(redact_values=(refresh_token,), allow_redirects=False, capture=False)
    auth_session = make_tracked_session(redact_values=(refresh_token,), allow_redirects=False, capture=False)

    try:
        auth_response = auth_session.get(
            f"{hosts.auth_host}/oauth/access-token",
            headers={"X-Refresh-Token": refresh_token},
            timeout=10,
        )
    except requests.exceptions.RequestException as e:
        return False, 0, str(e)

    if not auth_response.ok:
        if auth_response.status_code in (400, 401):
            return False, 401, "Invalid Squadcast refresh token"
        return False, auth_response.status_code, _error_message(auth_response)

    access_token = auth_response.json().get("data", {}).get("access_token")
    if not access_token:
        return False, 0, "Squadcast token exchange returned no access token"

    # Team-scoped endpoints require query params a probe can't guess, so probe /v3/teams for
    # them (the fan-out needs it anyway); org-level endpoints are probed directly.
    config = SQUADCAST_ENDPOINTS.get(endpoint) if endpoint else None
    probe_path = config.path if config is not None and config.team_param is None else "/v3/teams"
    probe_params: dict[str, Any] | None = None
    if config is not None and config.pagination == "audit_logs":
        today = datetime.now(UTC).date().isoformat()
        probe_params = {"startDate": today, "endDate": today, "pageNumber": 1, "pageSize": 1}

    try:
        response = session.get(
            f"{hosts.api_host}{probe_path}",
            params=probe_params,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
    except requests.exceptions.RequestException as e:
        return False, 0, str(e)

    if response.status_code == 200:
        return True, 200, None
    if response.status_code == 401:
        return False, 401, "Invalid Squadcast refresh token"
    if response.status_code == 403:
        return False, 403, "Your Squadcast account does not have access to this resource"

    return False, response.status_code, _error_message(response)
