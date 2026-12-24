import io
import csv
import time
import uuid
import zipfile
import datetime as dt
import tempfile
import dataclasses
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import structlog
from bingads.v13.reporting import ReportingDownloadParameters, ReportingException
from dateutil.relativedelta import relativedelta

from products.warehouse_sources.sources.sdk import ResumableSourceManager

from .schemas import DAILY_AGGREGATION, BingAdsResource

logger = structlog.get_logger(__name__)


@dataclasses.dataclass
class BingAdsResumeConfig:
    """Resume state for Bing Ads stats report fetches.

    The stats endpoints iterate over yearly date-range chunks; the resume checkpoint captures
    the next chunk's start date and the original end of the sync window so a restart reuses
    the same window instead of drifting forward to today.
    """

    next_start_date: str
    end_date: str


ENVIRONMENT = "production"
REPORT_POLL_INTERVAL_MS = 5000
# Bing builds the report on its own queue, and Microsoft documents generation as taking minutes to
# hours for a large request. A retry re-queues the report from scratch, so a deadline below that
# window never converges for an account whose reports are slow to build.
REPORT_TIMEOUT_MS = 1_800_000
# Bing can finish building a report in a failed state, which the SDK surfaces as a bare
# ReportingException carrying no reason beyond that status. Microsoft documents resubmitting the
# request as the remedy, so resubmit here before the sync gives up. Without this, one flake in Bing's
# report queue fails the whole run, and the pipeline's own retry refetches the chunk from scratch.
REPORT_GENERATION_ATTEMPTS = 3
REPORT_GENERATION_RETRY_DELAY_SECONDS = 30
# The batcher only caps what it accumulates between items, so one oversized item passes straight
# through and sets the activity's peak memory on its own. Paging the report keeps that peak bounded.
REPORT_PAGE_ROWS = 50_000
DEFAULT_CHUNK_SPAN = relativedelta(years=1)


def iter_csv_row_pages(csv_lines: Iterable[str], page_rows: int = REPORT_PAGE_ROWS) -> Iterator[list[dict[str, Any]]]:
    """Parse Bing Ads report CSV into pages of at most `page_rows` dictionaries.

    Bing writes an absent metric as "--", which the rest of the pipeline expects as None.
    """
    page: list[dict[str, Any]] = []
    for row in csv.DictReader(csv_lines):
        page.append({key: None if value in ("--", "") else value for key, value in row.items()})
        if len(page) >= page_rows:
            yield page
            page = []

    if page:
        yield page


def split_hourly_time_period(row: dict[str, Any]) -> dict[str, Any]:
    """Split an hourly report's `TimePeriod` ("<date>|<hour>") into an ISO date and an integer `Hour`.

    Bing writes the date as "3/15/2020 12:00:00 AM" by default and as "2020-03-15" under report
    format version 2.0, so both are accepted. The hour is 0 to 23 in UTC.
    """
    date_part, _, hour_part = (row.get("TimePeriod") or "").partition("|")
    if not hour_part:
        raise ValueError(f"Expected an hourly Bing Ads TimePeriod of the form '<date>|<hour>', got {date_part!r}")
    try:
        date = dt.date.fromisoformat(date_part)
    except ValueError:
        date = dt.datetime.strptime(date_part, "%m/%d/%Y %I:%M:%S %p").date()
    return {**row, "TimePeriod": date.isoformat(), "Hour": int(hour_part)}


def fetch_data_in_yearly_chunks(
    client: Any,
    resource: BingAdsResource,
    account_id: int,
    start_date: dt.date,
    end_date: dt.date,
    resumable_source_manager: ResumableSourceManager[BingAdsResumeConfig],
    chunk_span: relativedelta = DEFAULT_CHUNK_SPAN,
) -> Iterator[list[dict]]:
    """Fetch data in yearly chunks (or `chunk_span`) to handle Bing Ads API limitations.

    Bing Ads API performs better with smaller date ranges. This function splits
    large date ranges into yearly chunks and aggregates errors for better visibility.
    """
    # On resume, restart at the saved chunk boundary and preserve the original sync window
    # (end_date) so we don't drift if the worker restarts on a later day.
    if resumable_source_manager.can_resume() and (saved_state := resumable_source_manager.load_state()) is not None:
        start_date = dt.date.fromisoformat(saved_state.next_start_date)
        end_date = dt.date.fromisoformat(saved_state.end_date)

    current_start = start_date

    while current_start <= end_date:
        chunk_end = min(
            current_start + chunk_span,
            end_date,
        )

        try:
            data_pages = client.get_data_by_resource(
                resource=resource,
                account_id=account_id,
                start_date=dt.datetime.combine(current_start, dt.time.min),
                end_date=dt.datetime.combine(chunk_end, dt.time.max),
            )
            for page in data_pages:
                if page:
                    yield page
        except Exception as e:
            # Bing's retention boundary moves day by day, so the oldest chunk can land just
            # outside it and get rejected with InvalidCustomDateRangeEnd. That rejection is
            # deterministic — skip the out-of-retention chunk (advancing the checkpoint below) instead
            # of failing the whole sync. Any other error stays fatal so it can retry.
            if "InvalidCustomDateRangeEnd" not in str(e):
                raise
            logger.warning(
                "Skipping Bing Ads report chunk outside the retention window",
                resource=resource.value,
                chunk_start=current_start.isoformat(),
                chunk_end=chunk_end.isoformat(),
            )

        # Move to the day after chunk_end to avoid duplicate dates at chunk boundaries
        current_start = chunk_end + dt.timedelta(days=1)

        # Checkpoint only after a chunk has been fetched, so a resume re-attempts a failed
        # chunk rather than skipping past it.
        resumable_source_manager.save_state(
            BingAdsResumeConfig(
                next_start_date=current_start.isoformat(),
                end_date=end_date.isoformat(),
            )
        )


def build_report_request(
    service_factory: Any,
    report_config: dict,
    field_names: list[str],
    account_id: int,
    start_date: dt.datetime,
    end_date: dt.datetime,
) -> Any:
    """Build a Bing Ads report request object with all required configuration.

    The Bing Ads SDK uses a factory pattern to create report requests. This function
    encapsulates all the verbose setup into a single reusable function.
    """
    report_request = service_factory.create(report_config["report_type"])
    report_request.Aggregation = report_config.get("aggregation", DAILY_AGGREGATION)
    report_request.ExcludeColumnHeaders = False
    report_request.ExcludeReportFooter = True
    report_request.ExcludeReportHeader = True
    report_request.Format = "Csv"
    report_request.ReturnOnlyCompleteData = False
    report_request.ReportName = report_config["report_name"]

    # Configure columns
    report_columns = service_factory.create(report_config["column_array_type"])
    setattr(report_columns, report_config["column_field"], field_names)
    report_request.Columns = report_columns

    # Configure scope
    scope = service_factory.create(report_config["scope_type"])
    scope.AccountIds = {"long": [account_id]}
    scope.Campaigns = None
    if report_config["scope_type"] == "AccountThroughAdGroupReportScope":
        scope.AdGroups = None
    report_request.Scope = scope

    # Configure date range
    report_time = service_factory.create("ReportTime")
    custom_date_range_start = service_factory.create("Date")
    custom_date_range_start.Day = start_date.day
    custom_date_range_start.Month = start_date.month
    custom_date_range_start.Year = start_date.year
    report_time.CustomDateRangeStart = custom_date_range_start

    custom_date_range_end = service_factory.create("Date")
    custom_date_range_end.Day = end_date.day
    custom_date_range_end.Month = end_date.month
    custom_date_range_end.Year = end_date.year
    report_time.CustomDateRangeEnd = custom_date_range_end

    report_request.Time = report_time

    return report_request


def download_report_file(
    reporting_service_manager: Any,
    download_params: Any,
    report_type: str,
) -> str | None:
    """Build the report on Bing's queue and download it, resubmitting a failed generation.

    Each ``download_file`` call submits a fresh report request, so retrying is a plain re-call.
    """
    for attempt in range(1, REPORT_GENERATION_ATTEMPTS):
        try:
            return reporting_service_manager.download_file(download_params)
        except ReportingException as e:
            logger.warning(
                "Bing Ads report generation failed, resubmitting the report request",
                report_type=report_type,
                attempt=attempt,
                error=str(e),
            )
            time.sleep(REPORT_GENERATION_RETRY_DELAY_SECONDS)

    return reporting_service_manager.download_file(download_params)


def iter_report_row_pages(
    reporting_service_manager: Any,
    report_request: Any,
    report_type: str,
    account_id: int,
    page_rows: int = REPORT_PAGE_ROWS,
) -> Iterator[list[dict[str, Any]]]:
    """Download the report ZIP and yield its CSV rows in bounded pages.

    The CSV inside the ZIP is as large as the account's history, so every step stays streaming and
    peak memory follows `page_rows` rather than the report. The temporary directory lives for as
    long as the caller iterates, so a caller that abandons the iterator early must close it.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        filename = f"{report_type}_{account_id}_{uuid.uuid4()}.zip"

        download_params = ReportingDownloadParameters(
            report_request=report_request,
            result_file_directory=tmpdir,
            result_file_name=filename,
            overwrite_result_file=True,
            timeout_in_milliseconds=REPORT_TIMEOUT_MS,
        )

        result_file_path = download_report_file(reporting_service_manager, download_params, report_type)

        # Bing returns no file when the report completes with zero rows for the requested range
        # (e.g. a date window with no campaign activity). Treat that as an empty report instead of
        # crashing on Path(None).
        if result_file_path is None:
            return

        result_path = Path(result_file_path)
        with zipfile.ZipFile(result_path, "r") as zip_file:
            csv_files = [name for name in zip_file.namelist() if name.endswith(".csv")]
            if not csv_files:
                raise ValueError("No CSV file found in report ZIP")

            with zip_file.open(csv_files[0]) as raw_csv:
                # `utf-8-sig` drops the BOM Bing prefixes the report with, and `newline=""` leaves
                # newlines inside quoted fields for the csv module to handle.
                csv_lines = io.TextIOWrapper(raw_csv, encoding="utf-8-sig", newline="")
                yield from iter_csv_row_pages(csv_lines, page_rows=page_rows)
