from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests
from urllib3.util.retry import Retry

from products.warehouse_sources.sources.paypal.settings import (
    DISPUTE_HISTORY_DAYS,
    PAYPAL_ENDPOINTS,
    PAYPAL_HOSTS,
    TRANSACTION_HISTORY_DAYS,
    TRANSACTION_WINDOW_DAYS,
    PayPalEndpointConfig,
)
from products.warehouse_sources.sources.sdk import (
    ResumableSourceManager,
    SourceResponse,
    format_datetime,
    frozen,
    lift_nested,
    make_tracked_session,
    raise_for_retryable_status,
    raise_for_status_redacted,
    resolve_incremental_start,
    vendor_retry,
)

TOKEN_PATH = "/v1/oauth2/token"
REQUEST_TIMEOUT_SECONDS = 120
# Probes run inside an interactive request, so they never retry and give up fast.
PROBE_TIMEOUT_SECONDS = 10
TOO_LARGE = "PayPal error: RESULTSET_TOO_LARGE"
# Without `return=representation`, the plans list returns only ids, statuses and links.
_HEADERS = {"Accept": "application/json", "Prefer": "return=representation"}
MIN_TRANSACTION_WINDOW = timedelta(hours=1)


@frozen
class PayPalResumeConfig:
    # Transaction Search: the window to continue from, with the page inside it.
    window_start: str | None = None
    page: int = 1
    # Disputes: the opaque token of the next page.
    next_page_token: str | None = None
    # Transaction Search: the end of the window the saved page belongs to.
    window_end: str | None = None


def base_url(environment: str) -> str:
    host = PAYPAL_HOSTS.get(environment)
    if host is None:
        raise ValueError(f"Invalid PayPal environment: {environment}")
    return host


def _raise_for_paypal_error(response: requests.Response) -> None:
    """Raise for an error status, with PayPal's error `name` in the message.

    PayPal answers several distinct causes with a 400, and only the body's `name` tells them apart,
    so the non-retryable error map keys on the name.
    """
    try:
        body = response.json()
    except ValueError:
        body = None
    error_name = body.get("name") if isinstance(body, dict) else None
    try:
        raise_for_status_redacted(response)
    except requests.HTTPError as e:
        if error_name:
            raise requests.HTTPError(f"{e} (PayPal error: {error_name})", response=response) from e
        raise


class PayPalClient:
    def __init__(self, environment: str, client_id: str, client_secret: str) -> None:
        self._base_url = base_url(environment)
        self._auth = (client_id, client_secret)
        self._session = make_tracked_session(headers=_HEADERS, redact_values=(client_secret,))
        self._token: str | None = None

    def _mint_token(self) -> str:
        response = self._session.post(
            f"{self._base_url}{TOKEN_PATH}",
            data={"grant_type": "client_credentials"},
            auth=self._auth,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        raise_for_retryable_status(response, vendor="PayPal")
        raise_for_status_redacted(response)
        return str(response.json()["access_token"])

    def _send(self, path: str, params: dict[str, Any]) -> requests.Response:
        return self._session.get(
            f"{self._base_url}{path}",
            params=params,
            headers={"Authorization": f"Bearer {self._token}"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    @vendor_retry(attempts=5, backoff_max=60)
    def get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._token is None:
            self._token = self._mint_token()
        response = self._send(path, params)
        if response.status_code == 401:
            # A token lasts about nine hours, and a long sync can outlive it.
            self._token = self._mint_token()
            response = self._send(path, params)
        raise_for_retryable_status(response, vendor="PayPal")
        _raise_for_paypal_error(response)
        body = response.json()
        return body if isinstance(body, dict) else {}


def _format_reporting_datetime(value: datetime) -> str:
    # Transaction Search takes an RFC 3339 time with a numeric offset only.
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S-0000")


def _next_page_token(links: Any) -> str | None:
    if not isinstance(links, list):
        return None
    for link in links:
        if isinstance(link, dict) and link.get("rel") == "next" and isinstance(link.get("href"), str):
            tokens = parse_qs(urlparse(link["href"]).query).get("next_page_token")
            if tokens:
                return tokens[0]
    return None


def _has_more_pages(items: list[Any], total_pages: Any, page: int, page_size: int) -> bool:
    if not items:
        return False
    if isinstance(total_pages, int):
        return page < total_pages
    # Without `total_pages`, a full page may not be the last one.
    return len(items) >= page_size


def _transaction_rows(
    client: PayPalClient,
    config: PayPalEndpointConfig,
    manager: ResumableSourceManager[PayPalResumeConfig],
    resume: PayPalResumeConfig | None,
    should_use_incremental_field: bool,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    now = datetime.now(UTC)
    history_floor = (now - timedelta(days=TRANSACTION_HISTORY_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
    window_start = resolve_incremental_start(
        should_use_incremental_field, last_value, default=history_floor, floor=history_floor, now=now
    )
    page, window_end = 1, None
    if resume is not None and resume.window_start is not None:
        window_start = max(datetime.fromisoformat(resume.window_start), history_floor)
        page = max(resume.page, 1)
        # A resumed page must continue the same query, so it keeps the saved end.
        window_end = datetime.fromisoformat(resume.window_end) if resume.window_end else None

    step = timedelta(days=TRANSACTION_WINDOW_DAYS)
    while window_start < now:
        window_end = window_end or min(window_start + step, now)
        try:
            data = client.get(
                config.path,
                {
                    "start_date": _format_reporting_datetime(window_start),
                    "end_date": _format_reporting_datetime(window_end),
                    "fields": "all",
                    # The default (Y) leaves out denied and other non-balance-affecting transactions.
                    "balance_affecting_records_only": "N",
                    "page_size": config.page_size,
                    "page": page,
                },
            )
        except requests.HTTPError as error:
            # A window that matches more than 10,000 transactions is split until it fits.
            if page == 1 and TOO_LARGE in str(error) and window_end - window_start > MIN_TRANSACTION_WINDOW:
                step = (window_end - window_start) / 2
                window_end = window_start + step
                continue
            raise
        items = [lift_nested(row, "transaction_info") for row in data.get(config.data_selector) or []]
        more_pages = _has_more_pages(items, data.get("total_pages"), page, config.page_size)
        if more_pages:
            manager.save_state(
                PayPalResumeConfig(
                    window_start=window_start.isoformat(), page=page + 1, window_end=window_end.isoformat()
                )
            )
        elif window_end < now:
            manager.save_state(PayPalResumeConfig(window_start=window_end.isoformat(), page=1))
        if items:
            yield items
        else:
            manager.safe_point()
        if more_pages:
            page += 1
        else:
            window_start, window_end, page = window_end, None, 1


def _page_number_rows(
    client: PayPalClient,
    config: PayPalEndpointConfig,
    manager: ResumableSourceManager[PayPalResumeConfig],
    resume: PayPalResumeConfig | None,
) -> Iterator[list[dict[str, Any]]]:
    page = max(resume.page, 1) if resume is not None else 1
    while True:
        data = client.get(config.path, {"page": page, "page_size": config.page_size, "total_required": "true"})
        items = list(data.get(config.data_selector) or [])
        more_pages = _has_more_pages(items, data.get("total_pages"), page, config.page_size)
        if more_pages:
            manager.save_state(PayPalResumeConfig(page=page + 1))
        if items:
            yield items
        if not more_pages:
            return
        page += 1


def _dispute_rows(
    client: PayPalClient,
    config: PayPalEndpointConfig,
    manager: ResumableSourceManager[PayPalResumeConfig],
    resume: PayPalResumeConfig | None,
    should_use_incremental_field: bool,
    last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    params: dict[str, Any] = {"page_size": config.page_size}
    if should_use_incremental_field and last_value is not None:
        now = datetime.now(UTC)
        start = resolve_incremental_start(
            True, last_value, default=now, floor=now - timedelta(days=DISPUTE_HISTORY_DAYS), now=now
        )
        params["update_time_after"] = format_datetime(start, "iso_z_millis")

    token = resume.next_page_token if resume is not None else None
    while True:
        data = client.get(config.path, {**params, "next_page_token": token} if token else params)
        items = list(data.get(config.data_selector) or [])
        token = _next_page_token(data.get("links")) if items else None
        if token is not None:
            manager.save_state(PayPalResumeConfig(next_page_token=token))
        if items:
            yield items
        if token is None:
            return


def _balance_rows(client: PayPalClient, config: PayPalEndpointConfig) -> Iterator[list[dict[str, Any]]]:
    data = client.get(config.path, {"currency_code": "ALL"})
    # Each row carries the account and snapshot time that the payload gives once.
    items = [
        {**item, "account_id": data.get("account_id"), "as_of_time": data.get("as_of_time")}
        for item in data.get(config.data_selector) or []
    ]
    if items:
        yield items


def get_rows(
    environment: str,
    client_id: str,
    client_secret: str,
    endpoint: str,
    manager: ResumableSourceManager[PayPalResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> Iterator[list[dict[str, Any]]]:
    config = PAYPAL_ENDPOINTS[endpoint]
    client = PayPalClient(environment, client_id, client_secret)
    resume = manager.load_state() if manager.can_resume() else None

    if config.pagination == "date_window":
        yield from _transaction_rows(
            client, config, manager, resume, should_use_incremental_field, db_incremental_field_last_value
        )
    elif config.pagination == "page_token":
        yield from _dispute_rows(
            client, config, manager, resume, should_use_incremental_field, db_incremental_field_last_value
        )
    elif config.pagination == "page_number":
        yield from _page_number_rows(client, config, manager, resume)
    else:
        yield from _balance_rows(client, config)


def paypal_source(
    environment: str,
    client_id: str,
    client_secret: str,
    endpoint: str,
    manager: ResumableSourceManager[PayPalResumeConfig],
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Any,
) -> SourceResponse:
    config = PAYPAL_ENDPOINTS[endpoint]
    return SourceResponse(
        name=endpoint,
        items=lambda: get_rows(
            environment,
            client_id,
            client_secret,
            endpoint,
            manager,
            should_use_incremental_field,
            db_incremental_field_last_value,
        ),
        primary_keys=config.primary_key,
        partition_count=1,
        partition_size=1,
        partition_mode="datetime" if config.partition_key else None,
        partition_format="month" if config.partition_key else None,
        partition_keys=[config.partition_key] if config.partition_key else None,
        # PayPal documents no row order inside a window or a disputes page, so the watermark only
        # moves when a run completes.
        sort_mode=None,
    )


def _probe_session(client_secret: str) -> requests.Session:
    return make_tracked_session(retry=Retry(total=0), headers=_HEADERS, redact_values=(client_secret,))


def _probe_token(session: requests.Session, environment: str, client_id: str, client_secret: str) -> requests.Response:
    return session.post(
        f"{base_url(environment)}{TOKEN_PATH}",
        data={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        timeout=PROBE_TIMEOUT_SECONDS,
    )


def validate_credentials(environment: str, client_id: str, client_secret: str) -> tuple[bool, str | None]:
    """Mint a token: that alone proves that the app credentials match the environment."""
    if environment not in PAYPAL_HOSTS:
        return False, f"Invalid PayPal environment: {environment}"
    try:
        response = _probe_token(_probe_session(client_secret), environment, client_id, client_secret)
    except requests.RequestException:
        return False, "PostHog couldn't reach PayPal. Wait a few minutes and try again."
    if response.status_code == 200:
        return True, None
    if response.status_code in (400, 401):
        return False, "PayPal rejected these credentials. Check the client ID, the secret and the environment."
    return False, f"PayPal returned an unexpected status ({response.status_code}) while checking the credentials."


def _probe_params(config: PayPalEndpointConfig) -> dict[str, Any]:
    if config.pagination == "date_window":
        now = datetime.now(UTC)
        return {
            "start_date": _format_reporting_datetime(now - timedelta(days=1)),
            "end_date": _format_reporting_datetime(now),
            "page_size": 1,
        }
    if config.pagination == "single":
        return {"currency_code": "ALL"}
    return {"page_size": 1}


def check_endpoint_permissions(
    environment: str, client_id: str, client_secret: str, endpoints: list[str]
) -> dict[str, str | None]:
    """Name the tables whose REST app feature is off. Only a 403 counts, so a blip never blocks setup."""
    session = _probe_session(client_secret)
    try:
        token_response = _probe_token(session, environment, client_id, client_secret)
        token = token_response.json()["access_token"] if token_response.status_code == 200 else None
    except (requests.RequestException, ValueError, KeyError):
        token = None
    if token is None:
        return dict.fromkeys(endpoints)

    results: dict[str, str | None] = {}
    for name in endpoints:
        config = PAYPAL_ENDPOINTS.get(name)
        results[name] = None
        if config is None or config.required_feature is None:
            continue
        try:
            response = session.get(
                f"{base_url(environment)}{config.path}",
                params=_probe_params(config),
                headers={"Authorization": f"Bearer {token}"},
                timeout=PROBE_TIMEOUT_SECONDS,
            )
        except requests.RequestException:
            continue
        if response.status_code == 403:
            results[name] = (
                f"Your PayPal app can't read this table. Turn on {config.required_feature} for the app "
                "in the PayPal developer dashboard."
            )
    return results
