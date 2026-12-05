"""Checkout.com card issuing transactions (``GET /issuing/transactions``).

The listing is newest-first and pages with ``limit``/``skip``, but ``skip`` is capped
at 500, so one ``from``/``to`` range serves at most ``ISSUING_MAX_SKIP + ISSUING_PAGE_LIMIT``
rows. A range that is still full at the cap continues in a new range whose ``to`` is
the second after the oldest transaction read so far. The new range reads the boundary
rows again, and the sync drops the ones it already yielded.
"""

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any, Optional

from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.checkout_com.checkout_com import (
    CheckoutComResumeConfig,
    _error_details,
    _hosts,
    _make_auth,
)
from products.warehouse_sources.sources.checkout_com.payments import _to_datetime
from products.warehouse_sources.sources.checkout_com.reports import _make_api_session, _strip_links
from products.warehouse_sources.sources.sdk import ResumableSourceManager, SourceResponse, format_datetime

ISSUING_ENDPOINTS = ("issuing_transactions",)
ISSUING_INCREMENTAL_FIELD = "created_on"
ISSUING_PAGE_LIMIT = 100
ISSUING_MAX_SKIP = 500
REQUEST_TIMEOUT_SECONDS = 120
ONE_SECOND = timedelta(seconds=1)


def _whole_second(value: datetime) -> datetime:
    return value.replace(microsecond=0)


def _next_range_end(
    oldest: Optional[datetime],
    range_start: Optional[datetime],
    range_end: Optional[datetime],
    logger: FilteringBoundLogger,
) -> Optional[datetime]:
    if oldest is None:
        logger.error("Checkout.com issuing transactions page has no created_on value; stopping the listing early")
        return None
    # The second after the oldest row, so the rows at that timestamp are read again whether
    # the API treats `to` as inclusive or exclusive.
    next_end = _whole_second(oldest) + ONE_SECOND
    if range_end is not None and next_end >= range_end:
        # More rows share one second than one range can serve. Moving past them is the only
        # way forward, and the rows beyond the skip cap at that timestamp are not read.
        logger.error(
            "Checkout.com issuing transactions range is full within one second; some transactions may be missing",
            range_end=format_datetime(range_end),
        )
        next_end = range_end - ONE_SECOND
    if range_start is not None and next_end < _whole_second(range_start):
        logger.error(
            "Checkout.com issuing transactions range is full at its start; some transactions may be missing",
            range_start=format_datetime(range_start),
        )
        return None
    return next_end


def _oldest_second_ids(range_rows: list[tuple[Any, Optional[datetime]]]) -> set[str]:
    created = [created_on for _, created_on in range_rows if created_on is not None]
    if not created:
        return set()
    oldest_second = _whole_second(min(created))
    return {
        str(row_id)
        for row_id, created_on in range_rows
        if created_on is not None and _whole_second(created_on) == oldest_second
    }


def _get_rows(
    environment: str,
    client_id: str,
    client_secret: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CheckoutComResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> Iterator[list[dict[str, Any]]]:
    api_base = _hosts(environment)["api"]
    auth = _make_auth(environment, client_id, client_secret)
    session = _make_api_session(client_secret)
    url = f"{api_base}/issuing/transactions"

    range_start = _to_datetime(db_incremental_field_last_value) if should_use_incremental_field else None
    range_end: Optional[datetime] = None
    skip = 0
    # A full refresh does not dedupe on primary key, so boundary rows that an earlier range yielded are dropped.
    yielded_boundary_ids: set[str] = set()
    resumed_tail_ids: set[str] = set()
    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    if resume is not None:
        range_end = _to_datetime(resume.issuing_range_end)
        skip = resume.skip
        yielded_boundary_ids = set(resume.issuing_boundary_ids or ())
        resumed_tail_ids = set(resume.issuing_range_tail_ids or ())
    range_rows: list[tuple[Any, Optional[datetime]]] = []

    while True:
        params: dict[str, Any] = {"limit": ISSUING_PAGE_LIMIT}
        # The spec gives `skip` a minimum of 1, so the first page omits it.
        if skip:
            params["skip"] = skip
        if range_start is not None:
            params["from"] = format_datetime(range_start)
        if range_end is not None:
            params["to"] = format_datetime(range_end)

        response = session.get(url, params=params, auth=auth, timeout=REQUEST_TIMEOUT_SECONDS)
        if not response.ok:
            logger.error(
                f"Checkout.com API error: status={response.status_code}, url={url}, body={_error_details(response)}"
            )
            response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        transactions = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []
        range_rows.extend((row.get("id"), _to_datetime(row.get("created_on"))) for row in transactions)
        new_rows = [row for row in transactions if str(row.get("id")) not in yielded_boundary_ids]

        next_page: Optional[tuple[Optional[datetime], int]] = None
        if len(transactions) >= ISSUING_PAGE_LIMIT:
            if skip + ISSUING_PAGE_LIMIT <= ISSUING_MAX_SKIP:
                next_page = (range_end, skip + ISSUING_PAGE_LIMIT)
            else:
                created = [created_on for _, created_on in range_rows if created_on is not None]
                next_end = _next_range_end(min(created) if created else None, range_start, range_end, logger)
                if next_end is not None:
                    next_page = (next_end, 0)
                    yielded_boundary_ids = resumed_tail_ids | {
                        str(row_id)
                        for row_id, created_on in range_rows
                        if created_on is not None and created_on <= next_end
                    }
                    resumed_tail_ids = set()
                    range_rows = []

        if next_page is not None:
            resumable_source_manager.save_state(
                CheckoutComResumeConfig(
                    skip=next_page[1],
                    issuing_range_end=format_datetime(next_page[0]) if next_page[0] is not None else None,
                    issuing_boundary_ids=sorted(yielded_boundary_ids) or None,
                    issuing_range_tail_ids=sorted(resumed_tail_ids | _oldest_second_ids(range_rows)) or None,
                )
            )
        if new_rows:
            yield [_strip_links(transaction) for transaction in new_rows]
        if next_page is None:
            return
        range_end, skip = next_page


def checkout_com_issuing_source(
    environment: str,
    client_id: str,
    client_secret: str,
    schema_name: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CheckoutComResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    if schema_name not in ISSUING_ENDPOINTS:
        raise ValueError(f"Unknown Checkout.com schema: {schema_name}")

    return SourceResponse(
        name=schema_name,
        items=lambda: _get_rows(
            environment=environment,
            client_id=client_id,
            client_secret=client_secret,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=["id"],
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=["created_on"],
        # The API documents reverse chronological order, and each new range ends where the
        # last one stopped, so the rows arrive newest-first across ranges too.
        sort_mode="desc",
    )
