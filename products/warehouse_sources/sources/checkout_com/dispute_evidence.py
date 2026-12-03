"""Checkout.com dispute evidence and scheme files, fetched per dispute.

Neither has a listing endpoint: ``GET /disputes/{id}/evidence`` and
``GET /disputes/{id}/schemefiles`` take one dispute each. The sync walks the
disputes listing (the same ``limit``/``skip`` pages and ``last_update`` filter as
the disputes table) and fans out per dispute. A new evidence upload or scheme file
moves the dispute's ``last_update``, so the child tables advance on that value.
"""

from collections.abc import Iterator
from typing import Any, Optional
from urllib.parse import quote

import requests
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.checkout_com.checkout_com import (
    PAGE_SIZE,
    CheckoutComResumeConfig,
    _error_details,
    _hosts,
    _make_auth,
)
from products.warehouse_sources.sources.checkout_com.reports import _make_api_session, _strip_links
from products.warehouse_sources.sources.sdk import OAuth2Auth, ResumableSourceManager, SourceResponse, format_datetime

DISPUTE_EVIDENCE_ENDPOINT = "dispute_evidence"
DISPUTE_SCHEME_FILES_ENDPOINT = "dispute_scheme_files"
DISPUTE_FANOUT_ENDPOINTS = (DISPUTE_EVIDENCE_ENDPOINT, DISPUTE_SCHEME_FILES_ENDPOINT)
DISPUTE_FANOUT_INCREMENTAL_FIELD = "dispute_last_update"
REQUEST_TIMEOUT_SECONDS = 120


def _get_json(
    session: requests.Session,
    auth: OAuth2Auth,
    url: str,
    logger: FilteringBoundLogger,
    params: Optional[dict[str, Any]] = None,
    allow_404: bool = False,
) -> Optional[dict[str, Any]]:
    """One GET. With `allow_404`, a 404 is `None`: a dispute without evidence or scheme files has nothing to read."""
    response = session.get(url, params=params, auth=auth, timeout=REQUEST_TIMEOUT_SECONDS)
    if allow_404 and response.status_code == 404:
        return None
    if not response.ok:
        logger.error(
            f"Checkout.com API error: status={response.status_code}, url={url}, body={_error_details(response)}"
        )
        response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else None


def _parent_fields(dispute: dict[str, Any]) -> dict[str, Any]:
    # These always win over same-named fields in the child response.
    return {
        "dispute_id": dispute["id"],
        DISPUTE_FANOUT_INCREMENTAL_FIELD: dispute.get("last_update"),
        "dispute_received_on": dispute.get("received_on"),
    }


def _evidence_rows(payload: Optional[dict[str, Any]], dispute: dict[str, Any]) -> list[dict[str, Any]]:
    evidence = _strip_links(payload) if payload else {}
    if not evidence:
        return []
    return [{**evidence, **_parent_fields(dispute)}]


def _scheme_file_rows(payload: Optional[dict[str, Any]], dispute: dict[str, Any]) -> list[dict[str, Any]]:
    files = payload.get("files") if payload else None
    if not isinstance(files, list):
        return []
    return [
        {**_strip_links(scheme_file), **_parent_fields(dispute)}
        for scheme_file in files
        if isinstance(scheme_file, dict) and scheme_file.get("file")
    ]


def _get_rows(
    environment: str,
    client_id: str,
    client_secret: str,
    schema_name: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CheckoutComResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
) -> Iterator[list[dict[str, Any]]]:
    api_base = _hosts(environment)["api"]
    auth = _make_auth(environment, client_id, client_secret)
    session = _make_api_session(client_secret)
    child_path, to_rows = (
        ("evidence", _evidence_rows) if schema_name == DISPUTE_EVIDENCE_ENDPOINT else ("schemefiles", _scheme_file_rows)
    )

    base_params: dict[str, Any] = {"limit": PAGE_SIZE}
    if should_use_incremental_field and db_incremental_field_last_value is not None:
        base_params["from"] = format_datetime(db_incremental_field_last_value)

    resume = resumable_source_manager.load_state() if resumable_source_manager.can_resume() else None
    skip = resume.skip if resume is not None else 0

    while True:
        payload = _get_json(session, auth, f"{api_base}/disputes", logger, params={**base_params, "skip": skip})
        data = payload.get("data") if payload else None
        disputes = [row for row in data if isinstance(row, dict)] if isinstance(data, list) else []

        for index, dispute in enumerate(disputes):
            dispute_id = dispute.get("id")
            if not isinstance(dispute_id, str) or not dispute_id:
                continue
            child = _get_json(
                session, auth, f"{api_base}/disputes/{quote(dispute_id, safe='')}/{child_path}", logger, allow_404=True
            )
            rows = to_rows(child, dispute)
            # A full refresh does not dedupe on primary key, so a resume must not repeat a dispute.
            resumable_source_manager.save_state(CheckoutComResumeConfig(skip=skip + index + 1))
            if rows:
                yield rows
            else:
                resumable_source_manager.safe_point()

        total_count = payload.get("total_count") if payload else None
        next_skip = skip + len(disputes)
        if len(disputes) < PAGE_SIZE or (isinstance(total_count, int) and next_skip >= total_count):
            return
        skip = next_skip


def checkout_com_dispute_fanout_source(
    environment: str,
    client_id: str,
    client_secret: str,
    schema_name: str,
    logger: FilteringBoundLogger,
    resumable_source_manager: ResumableSourceManager[CheckoutComResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    if schema_name not in DISPUTE_FANOUT_ENDPOINTS:
        raise ValueError(f"Unknown Checkout.com schema: {schema_name}")

    # Scheme file ids are not documented as unique across disputes, so the dispute is part of the key.
    primary_keys = ["dispute_id"] if schema_name == DISPUTE_EVIDENCE_ENDPOINT else ["dispute_id", "file"]

    return SourceResponse(
        name=schema_name,
        items=lambda: _get_rows(
            environment=environment,
            client_id=client_id,
            client_secret=client_secret,
            schema_name=schema_name,
            logger=logger,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
        ),
        primary_keys=primary_keys,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=["dispute_received_on"],
        # Rows follow the disputes listing order, which the API does not document per field.
        sort_mode=None,
    )
