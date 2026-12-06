"""Read-only client for Mailtrap's account API, used by the provider import. See https://docs.mailtrap.io/api-docs.

The customer owns the token, so per /routing-outbound-api-calls this honors 429 here rather than going through
`posthog/egress/`. Mailtrap limits each token to 150 requests every 10 seconds, and each account to 200 contact reads and
10 suppression reads a minute (https://docs.mailtrap.io/api-docs/rate-limits). The import stays well under each, so the
customer's own API calls keep room.

The token picks the account, so no path names one. A request only ever goes to the configured host: the client sends
`next_token` back as a parameter and never follows a URL from a response.
"""

import time
from collections.abc import Iterator
from typing import Any

from django.conf import settings

import requests

from posthog.dataclasses import frozen

SUPPRESSION_PAGE_SIZE = 1000
CONTACT_PAGE_SIZE = 50
# Seconds between requests, by the start of the path. Each stays under its documented limit with room to spare.
_INTERVALS: tuple[tuple[str, float], ...] = (
    ("/api/suppressions", 7.5),
    ("/api/contacts", 0.5),
)
DEFAULT_INTERVAL_SECONDS = 0.2
MAX_RATE_LIMIT_WAITS = 5
MAX_WAIT_SECONDS = 60
# A long import sees the odd timeout or 5xx. Retrying here keeps them from using up the whole step's retries.
MAX_TRANSIENT_RETRIES = 3
TRANSIENT_RETRY_BASE_SECONDS = 2
DEFAULT_TIMEOUT_SECONDS = 30
USER_AGENT = "posthog-messaging-import/1.0"


class MailtrapAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class MailtrapTokenRejected(MailtrapAPIError):
    """The token is wrong, expired or deleted."""


class MailtrapAccessDenied(MailtrapAPIError):
    """Mailtrap accepts the token but its permissions don't cover this data."""


class MailtrapRateLimited(MailtrapAPIError):
    """Mailtrap kept answering 429 after the client waited."""


@frozen
class MailtrapPage:
    data: list[dict[str, Any]]
    # Where the next page starts, or None on the last page.
    next_after: str | None


class MailtrapClient:
    def __init__(
        self,
        api_token: str,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        max_rate_limit_waits: int = MAX_RATE_LIMIT_WAITS,
        max_transient_retries: int = MAX_TRANSIENT_RETRIES,
    ):
        self._api_token = api_token
        self._timeout = timeout
        self._max_rate_limit_waits = max_rate_limit_waits
        self._max_transient_retries = max_transient_retries
        self._next_request_at: dict[str, float] = {}

    def __repr__(self) -> str:
        return "MailtrapClient()"

    def rows(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """An endpoint that answers with its rows at once, as a bare array or wrapped in `data`."""
        body = self.get(path, params)
        rows = body.get("data") if isinstance(body, dict) else body
        if not isinstance(rows, list):
            raise MailtrapAPIError(f"Mailtrap sent an unexpected response for {path}.")
        return [row for row in rows if isinstance(row, dict)]

    def suppression_pages(self, after_id: str | None = None) -> Iterator[MailtrapPage]:
        """Suppressions in pages of up to 1000. Mailtrap has no next page marker, so a short page is the last."""
        while True:
            rows = self.rows("/api/suppressions", {"last_id": after_id} if after_id else None)
            last_id = rows[-1].get("id") if rows else None
            full = len(rows) >= SUPPRESSION_PAGE_SIZE and last_id
            next_after = str(last_id) if full else None
            yield MailtrapPage(data=rows, next_after=next_after)
            if not next_after:
                return
            after_id = next_after

    def contact_pages(self, after_token: str | None = None, status: str | None = None) -> Iterator[MailtrapPage]:
        token = after_token
        while True:
            params: dict[str, Any] = {"per_page": CONTACT_PAGE_SIZE}
            if status:
                params["status"] = status
            if token:
                params["token"] = token
            body = self.get("/api/contacts", params)
            rows = body.get("data") if isinstance(body, dict) else None
            if not isinstance(rows, list):
                raise MailtrapAPIError("Mailtrap sent an unexpected response for /api/contacts.")
            pagination = body.get("pagination")
            next_token = pagination.get("next_token") if isinstance(pagination, dict) else None
            next_after = str(next_token) if next_token not in (None, "") and rows else None
            # A cursor that doesn't move would read the same page forever.
            if next_after == token:
                next_after = None
            yield MailtrapPage(data=[row for row in rows if isinstance(row, dict)], next_after=next_after)
            if not next_after:
                return
            token = next_after

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        waits = 0
        retries_left = self._max_transient_retries
        while True:
            self._pace(path)
            try:
                response = requests.get(
                    f"{settings.MESSAGING_MAILTRAP_API_URL}{path}",
                    params=params,
                    headers={"Api-Token": self._api_token, "Accept": "application/json", "User-Agent": USER_AGENT},
                    timeout=self._timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as e:
                if retries_left:
                    retries_left -= 1
                    time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (self._max_transient_retries - retries_left))
                    continue
                # The exception text can hold the request's details, so only its type leaves this function.
                raise MailtrapAPIError(f"Couldn't reach Mailtrap ({type(e).__name__}).") from None
            if response.status_code == 429:
                if waits >= self._max_rate_limit_waits:
                    raise MailtrapRateLimited("Mailtrap asked PostHog to slow down.", status_code=429)
                waits += 1
                time.sleep(min(max(_interval(path), 2**waits), MAX_WAIT_SECONDS))
                continue
            if response.status_code >= 500 and retries_left:
                retries_left -= 1
                time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (self._max_transient_retries - retries_left))
                continue
            return _parse(response, path)

    def _pace(self, path: str) -> None:
        family = _family(path)
        now = time.monotonic()
        next_at = self._next_request_at.get(family, 0.0)
        if now < next_at:
            time.sleep(next_at - now)
        self._next_request_at[family] = max(now, next_at) + _interval(path)


def _family(path: str) -> str:
    return next((prefix for prefix, _ in _INTERVALS if path.startswith(prefix)), "")


def _interval(path: str) -> float:
    return next((seconds for prefix, seconds in _INTERVALS if path.startswith(prefix)), DEFAULT_INTERVAL_SECONDS)


def _parse(response: requests.Response, path: str) -> Any:
    status = response.status_code
    if status == 401:
        raise MailtrapTokenRejected("Mailtrap rejected the token.", status_code=status)
    if status == 403:
        raise MailtrapAccessDenied(f"Mailtrap refused to let this token read {path}.", status_code=status)
    if not response.ok:
        raise MailtrapAPIError(f"Mailtrap returned HTTP {status}.", status_code=status)
    try:
        return response.json()
    except ValueError:
        raise MailtrapAPIError("Mailtrap sent an unexpected response.", status_code=status) from None
