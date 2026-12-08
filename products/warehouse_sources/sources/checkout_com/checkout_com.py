import dataclasses
from typing import Any, Optional

import requests

from products.warehouse_sources.sources.sdk import (
    OAuth2Auth,
    OffsetPaginator,
    RESTAPIConfig,
    ResumableSourceManager,
    SourceResponse,
    format_datetime,
    make_tracked_session,
    rest_api_resource,
    validate_via_probe,
)

CHECKOUT_HOSTS = {
    "production": {"api": "https://api.checkout.com", "auth": "https://access.checkout.com/connect/token"},
    "sandbox": {
        "api": "https://api.sandbox.checkout.com",
        "auth": "https://access.sandbox.checkout.com/connect/token",
    },
}
# Disputes list pages cap at 250.
PAGE_SIZE = 250

# Checkout.com has no list-all-payments endpoint; disputes are the one API list
# surface. Bulk payment data ships as generated report files, handled in reports.py.
ENDPOINTS = ("disputes",)


@dataclasses.dataclass(frozen=True)
class CheckoutComResumeConfig:
    """Checkpoint for whichever endpoint the running job syncs.

    One dataclass covers disputes and the report tables because a job only ever
    syncs one schema, so the unused fields simply stay at their defaults.
    """

    # Disputes (and the dispute evidence and issuing transaction listings) paginate
    # with limit/skip; static params are rebuilt from job inputs on resume.
    skip: int = 0
    # Report tables checkpoint the last fully-yielded report, so a resume
    # fast-forwards the listing and skips what already synced.
    report_created_on: str | None = None
    report_id: str | None = None
    # Payments-search tables checkpoint the end of the last fully-processed
    # search window, which becomes the next attempt's range start.
    search_window_to: str | None = None
    # Issuing transactions page newest-first within a `to`-bounded range (with `skip`
    # above), so the range end is part of the checkpoint.
    issuing_range_end: str | None = None
    # Boundary rows of the previous issuing range that the current range reads again.
    issuing_boundary_ids: list[str] | None = None
    # Rows of the current issuing range, yielded before this checkpoint, that share its oldest
    # second. Only those can fall into the next range's boundary.
    issuing_range_tail_ids: list[str] | None = None


def _hosts(environment: str) -> dict[str, str]:
    hosts = CHECKOUT_HOSTS.get(environment)
    if hosts is None:
        raise ValueError(f"Invalid Checkout.com environment: {environment}")
    return hosts


def _make_auth(environment: str, client_id: str, client_secret: str) -> OAuth2Auth:
    # Checkout.com's token endpoint takes the client credentials as HTTP Basic
    # auth; tokens last ~1h and the framework re-mints on expiry mid-run.
    return OAuth2Auth(
        token_url=_hosts(environment)["auth"],
        client_id=client_id,
        client_secret=client_secret,
        grant_type="client_credentials",
        client_auth_method="basic",
    )


def _error_details(response: requests.Response) -> str:
    """Bounded body excerpt for API error logs.

    Checkout.com 4xx bodies carry the machine-readable failure reason (`error_type` and
    `error_codes`) that the status line hides, e.g. a 422 naming the invalid request
    field. Bounded so an unexpected HTML error page can't flood the log.
    """
    return (response.text or "").strip()[:500]


def validate_credentials(environment: str, client_id: str, client_secret: str) -> bool:
    """Confirm the API credentials are valid by minting a token and probing disputes."""
    try:
        hosts = _hosts(environment)
        auth = _make_auth(environment, client_id, client_secret)
    except ValueError:
        return False
    ok, _status = validate_via_probe(
        lambda: make_tracked_session(redact_values=(client_secret,)),
        f"{hosts['api']}/disputes?limit=1",
        auth=auth,
        # 403 means the token minted (keys are valid) but lacks the disputes
        # scope — accept at create time, like the mint-only check did; the
        # sync-time non-retryable copy guides the scope fix.
        ok_statuses=(200, 403),
    )
    return ok


def checkout_com_source(
    environment: str,
    client_id: str,
    client_secret: str,
    endpoint: str,
    team_id: int,
    job_id: str,
    resumable_source_manager: ResumableSourceManager[CheckoutComResumeConfig],
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Optional[Any] = None,
) -> SourceResponse:
    params: dict[str, Any] = {"limit": PAGE_SIZE}
    if should_use_incremental_field and db_incremental_field_last_value is not None:
        # `from` filters on a dispute's last_update timestamp.
        params["from"] = format_datetime(db_incremental_field_last_value)

    config: RESTAPIConfig = {
        "client": {
            "base_url": _hosts(environment)["api"],
            "auth": _make_auth(environment, client_id, client_secret),
            # Disputes paginate with limit/skip and report a grand total_count.
            "paginator": OffsetPaginator(limit=PAGE_SIZE, offset_param="skip", total_path="total_count"),
        },
        "resources": [
            {
                "name": endpoint,
                "endpoint": {
                    "path": endpoint,
                    "params": params,
                    # A missing `data` key means no rows (the pre-framework code
                    # treated it as end-of-list), so the selector is not required.
                    "data_selector": "data",
                },
            }
        ],
    }

    initial_paginator_state: Optional[dict[str, Any]] = None
    if resumable_source_manager.can_resume():
        resume = resumable_source_manager.load_state()
        if resume is not None:
            initial_paginator_state = {"offset": resume.skip}

    def save_checkpoint(state: Optional[dict[str, Any]]) -> None:
        # Persist only while a next page remains; saved AFTER the page is yielded
        # so a crash re-yields the last page (merge dedupes on primary key)
        # rather than skipping it.
        if state and state.get("offset") is not None:
            resumable_source_manager.save_state(CheckoutComResumeConfig(skip=int(state["offset"])))

    resource = rest_api_resource(
        config,
        team_id,
        job_id,
        db_incremental_field_last_value if should_use_incremental_field else None,
        resume_hook=save_checkpoint,
        initial_paginator_state=initial_paginator_state,
    )

    return SourceResponse(
        name=endpoint,
        items=lambda: resource,
        primary_keys=["id"],
        partition_count=1,
        partition_size=1,
        partition_mode="datetime",
        partition_format="month",
        partition_keys=["received_on"],
        # Disputes are returned newest-first; the pipeline commits desc
        # watermarks only when a run completes.
        sort_mode="desc",
        column_hints=resource.column_hints,
    )
