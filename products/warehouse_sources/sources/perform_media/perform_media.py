from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any, Optional

from requests import Response
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.perform_media.settings import (
    DATE_DIMENSION,
    HISTORY_DAYS,
    MEASURES,
    PAGE_SIZE,
    PERFORM_MEDIA_BASE_URL,
    PERFORM_MEDIA_REPORTS,
    REPORTS_PATH,
    PerformMediaReportConfig,
)
from products.warehouse_sources.sources.sdk import (
    BearerTokenAuth,
    PageNumberPaginator,
    RESTClient,
    ResumableSourceManager,
    SourceResponse,
    frozen,
    make_tracked_session,
)

REQUEST_TIMEOUT = (10, 120)
# Setup waits on the probe, so it gets one short attempt.
PROBE_TIMEOUT = (10, 30)

# The response sample in the API docs is an image. The text says the body holds the records and a
# `rowCount` of every matching row, so these are the names we read.
DATA_SELECTOR = "data"


@frozen
class PerformMediaResumeConfig:
    next_day: str
    next_page: int | None = None


class PerformMediaPaginator(PageNumberPaginator):
    """Walks `paging.pageNumber` in the request body until a short page or `rowCount` rows."""

    def __init__(self, page_size: int = PAGE_SIZE) -> None:
        super().__init__(base_page=1, page_param="paging.pageNumber", param_location="json")
        self.page_size = page_size

    def update_state(self, response: Response, data: Optional[list[Any]] = None) -> None:
        super().update_state(response, data)
        if not self._has_next_page:
            return
        if data is not None and len(data) < self.page_size:
            self._has_next_page = False
            return
        row_count = _row_count(response)
        # `self.page` already points at the next page.
        if row_count is not None and (self.page - self.base_page) * self.page_size >= row_count:
            self._has_next_page = False


def _row_count(response: Response) -> int | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    metadata = body.get("metadata")
    for container in (metadata if isinstance(metadata, dict) else {}, body):
        value = container.get("rowCount")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def to_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def latest_report_day(now: datetime | None = None) -> date:
    # The API rejects dates in the future, in a time zone it doesn't document. Twelve hours behind UTC
    # is a day that has started everywhere, so the request is never ahead of the API's today.
    return ((now or datetime.now(UTC)) - timedelta(hours=12)).date()


def report_body(report: PerformMediaReportConfig, day: date, page_size: int = PAGE_SIZE) -> dict[str, Any]:
    return {
        # Both bounds are inclusive, so one day is a range from and to that day.
        "dateFilter": {"start": day.isoformat(), "end": day.isoformat()},
        "dimensions": [
            {"field": dimension.field, "outputName": dimension.output_name}
            for dimension in (DATE_DIMENSION, *report.dimensions)
        ],
        "measures": [{"field": measure.field, "outputName": measure.output_name} for measure in MEASURES],
        "paging": {"pageNumber": 1, "pageSize": page_size},
    }


def _report_rows(
    client: RESTClient,
    report: PerformMediaReportConfig,
    start: date,
    end: date,
    start_page: int | None,
    manager: ResumableSourceManager[PerformMediaResumeConfig],
) -> Iterator[list[dict[str, Any]]]:
    next_page_state: dict[str, Any] = {}

    def remember_next_page(state: Optional[dict[str, Any]], has_next: bool) -> None:
        next_page_state.clear()
        if has_next and state:
            next_page_state.update(state)

    day = start
    page = start_page
    while day <= end:
        for rows in client.paginate(
            REPORTS_PATH,
            method="post",
            json=report_body(report, day),
            paginator=PerformMediaPaginator(),
            data_selector=DATA_SELECTOR,
            data_selector_required=True,
            initial_paginator_state={"page": page} if page else None,
            page_state_hook=remember_next_page,
        ):
            next_day = day + timedelta(days=1)
            if next_page_state.get("page"):
                manager.save_state(
                    PerformMediaResumeConfig(next_day=day.isoformat(), next_page=int(next_page_state["page"]))
                )
            elif next_day <= end:
                manager.save_state(PerformMediaResumeConfig(next_day=next_day.isoformat()))
            if rows:
                # Each request covers one day, so the day is the date of every row it returns.
                yield [{**row, "date": day} for row in rows]
            else:
                manager.safe_point()
        day += timedelta(days=1)
        page = None


def perform_media_source(
    access_token: str,
    endpoint: str,
    resumable_source_manager: ResumableSourceManager[PerformMediaResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
    history_start: Optional[datetime] = None,
) -> SourceResponse:
    report = PERFORM_MEDIA_REPORTS[endpoint]
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None

    end = latest_report_day()
    earliest = end - timedelta(days=HISTORY_DAYS)
    start_page: int | None = None
    if resume is not None:
        start = date.fromisoformat(resume.next_day)
        start_page = resume.next_page
    elif should_use_incremental_field and db_incremental_field_last_value is not None:
        start = to_date(db_incremental_field_last_value)
    elif history_start is not None:
        start = history_start.date()
    else:
        start = earliest
    if start < earliest:
        # A cursor or a recorded history start older than the API's lookback would fail every request.
        start, start_page = earliest, None

    client = RESTClient(
        base_url=PERFORM_MEDIA_BASE_URL, auth=BearerTokenAuth(access_token), request_timeout=REQUEST_TIMEOUT
    )
    return SourceResponse(
        name=endpoint,
        items=lambda: _report_rows(client, report, start, end, start_page, resumable_source_manager),
        primary_keys=list(report.primary_keys),
        # Days are requested in order, so rows arrive in date order.
        sort_mode="asc",
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=["date"],
    )


def validate_credentials(access_token: str) -> tuple[bool, str | None]:
    """Request a one-row report for yesterday to prove the token can read report data."""
    could_not_connect = "Could not connect to Perform Media. Try again in a minute."
    day = latest_report_day() - timedelta(days=1)
    body = {
        "dateFilter": {"start": day.isoformat(), "end": day.isoformat()},
        "dimensions": [{"field": DATE_DIMENSION.field, "outputName": DATE_DIMENSION.output_name}],
        "measures": [{"field": "impressions", "outputName": "impressions"}],
        "paging": {"pageNumber": 1, "pageSize": 50},
    }
    try:
        response = make_tracked_session(
            redact_values=(access_token,), allow_redirects=False, retry=Retry(total=0)
        ).post(
            f"{PERFORM_MEDIA_BASE_URL}{REPORTS_PATH}",
            json=body,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=PROBE_TIMEOUT,
        )
    except Exception:  # noqa: BLE001 — a credential probe must never raise; any failure means "not validated"
        return False, could_not_connect
    if response.status_code == 200:
        return True, None
    if response.status_code in (401, 403):
        return (
            False,
            "Perform Media rejected the access token. Ask your Perform Media account manager for a new one.",
        )
    if response.status_code == 400:
        return False, "Perform Media rejected the test report request. Contact PostHog support."
    return False, could_not_connect
