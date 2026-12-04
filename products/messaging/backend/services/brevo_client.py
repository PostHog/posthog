"""Read-only client for Brevo's API v3, used by the provider import. See https://developers.brevo.com/reference.

Requests go through the recorded `posthog/egress/brevo` domain. The customer owns the key, so the domain doesn't gate
calls, and this client honors Brevo's limits itself: it waits out a 429, and it waits for the window to reset when a
response says none of the limit is left. Brevo limits each group of endpoints separately and some to 100 requests an
hour, so a long wait is normal. See https://developers.brevo.com/docs/api-limits.
"""

import time
from collections.abc import Iterator
from typing import Any

from django.conf import settings

import requests

from posthog.dataclasses import frozen
from posthog.egress.brevo import brevo_request

# The fastest Brevo allows on any endpoint an import reads is 10 requests a second, on the contacts endpoints.
REQUESTS_PER_SECOND = 5
MAX_RATE_LIMIT_WAITS = 5
# Brevo's hourly limits reset up to an hour later. The step keeps heartbeating while it waits.
MAX_RATE_LIMIT_WAIT_SECONDS = 60 * 60
# A long import sees the odd timeout or 5xx. Retrying here keeps them from using up the whole step's retries.
MAX_TRANSIENT_RETRIES = 3
TRANSIENT_RETRY_BASE_SECONDS = 2
DEFAULT_TIMEOUT_SECONDS = 60
EGRESS_SOURCE = "messaging_provider_import"
USER_AGENT = "posthog-messaging-import/1.0"
CONSENT_GROUPS_OFF_CODE = "CONSENT_GROUP_NOT_ENABLED"


class BrevoAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class BrevoKeyRejected(BrevoAPIError):
    """The key is wrong, deleted, or Brevo blocks it from this address."""


class BrevoKeyCannotRead(BrevoAPIError):
    """The key is real but can't read this data."""


class BrevoFeatureOff(BrevoAPIError):
    """The account doesn't have the feature this endpoint reads, such as consent groups."""


class BrevoRateLimited(BrevoAPIError):
    """Brevo kept answering 429 after the client waited."""


@frozen
class BrevoPage:
    items: list[dict[str, Any]]
    next_offset: int | None


class BrevoClient:
    def __init__(
        self,
        api_key: str,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        max_rate_limit_waits: int = MAX_RATE_LIMIT_WAITS,
    ) -> None:
        self._api_key = api_key
        self._timeout = timeout
        self._max_rate_limit_waits = max_rate_limit_waits
        self._next_request_at = 0.0

    def __repr__(self) -> str:
        return "BrevoClient()"

    def pages(
        self,
        path: str,
        items_key: str,
        *,
        limit: int,
        offset: int = 0,
        params: dict[str, str | int] | None = None,
        total_key: str = "count",
        sortable: bool = True,
    ) -> Iterator[BrevoPage]:
        """Yields each page of an offset-paged list, oldest first where the endpoint sorts, so a record added during
        the read lands at the end."""
        sort: dict[str, str | int] = {"sort": "asc"} if sortable else {}
        while True:
            body = self.get(path, {**sort, **(params or {}), "limit": limit, "offset": offset})
            items = body.get(items_key, [])
            # Brevo leaves the list out of an empty response.
            if items is None:
                items = []
            if not isinstance(items, list):
                raise BrevoAPIError(f"Brevo sent an unexpected response for {path}.")
            total = body.get(total_key)
            next_offset = offset + len(items)
            # An empty page ends the list even when the total says otherwise, so a wrong total can't loop forever.
            done = not items or (next_offset >= total if isinstance(total, int) else len(items) < limit)
            yield BrevoPage(items=items, next_offset=None if done else next_offset)
            if done:
                return
            offset = next_offset

    def get(self, path: str, params: dict[str, str | int] | None = None) -> dict[str, Any]:
        waits = 0
        # A client that doesn't wait out a rate limit, like the key check, doesn't retry either.
        retries_left = MAX_TRANSIENT_RETRIES if self._max_rate_limit_waits else 0
        while True:
            self._pace()
            try:
                response = brevo_request(
                    "GET",
                    f"{settings.MESSAGING_BREVO_API_URL}{path}",
                    source=EGRESS_SOURCE,
                    params=params,
                    headers={"api-key": self._api_key, "User-Agent": USER_AGENT},
                    timeout=self._timeout,
                )
            except requests.RequestException as e:
                if retries_left:
                    time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (MAX_TRANSIENT_RETRIES - retries_left + 1))
                    retries_left -= 1
                    continue
                # The exception text can hold the request's details, so only its type leaves this function.
                raise BrevoAPIError(f"Couldn't reach Brevo ({type(e).__name__}).") from None
            if response.status_code == 429:
                if waits >= self._max_rate_limit_waits:
                    raise BrevoRateLimited("Brevo asked PostHog to slow down.", status_code=429)
                time.sleep(_reset_seconds(response, waits))
                waits += 1
                continue
            if response.status_code >= 500 and retries_left:
                time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (MAX_TRANSIENT_RETRIES - retries_left + 1))
                retries_left -= 1
                continue
            if self._max_rate_limit_waits and _header_number(response, "x-sib-ratelimit-remaining") == 0:
                # The next request in this window would get a 429, so it waits for the reset instead.
                self._next_request_at = max(self._next_request_at, time.monotonic() + _reset_seconds(response, 0))
            return _parse(response)

    def _pace(self) -> None:
        now = time.monotonic()
        if now < self._next_request_at:
            time.sleep(self._next_request_at - now)
        self._next_request_at = max(now, self._next_request_at) + 1 / REQUESTS_PER_SECOND


def _header_number(response: requests.Response, name: str) -> float | None:
    try:
        return float(response.headers[name])
    except (KeyError, ValueError):
        return None


def _reset_seconds(response: requests.Response, waits: int) -> float:
    """Brevo gives the time left in the window in `x-sib-ratelimit-reset`. Without it the wait doubles each time."""
    seconds = _header_number(response, "x-sib-ratelimit-reset")
    if seconds is None:
        seconds = _header_number(response, "retry-after")
    if seconds is None:
        seconds = float(2**waits)
    return min(max(seconds, 1.0), MAX_RATE_LIMIT_WAIT_SECONDS)


def _parse(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    status = response.status_code
    if response.ok:
        # Brevo answers 204 with no body for some empty results.
        if body is None and status == 204:
            return {}
        if not isinstance(body, dict):
            raise BrevoAPIError("Brevo sent a response PostHog couldn't read.", status_code=status)
        return body
    code = str(body.get("code")) if isinstance(body, dict) and body.get("code") is not None else None
    if status == 401:
        raise BrevoKeyRejected("Brevo rejected the API key.", status_code=status, code=code)
    if status == 403 and code == CONSENT_GROUPS_OFF_CODE:
        raise BrevoFeatureOff("Consent groups are off in this Brevo account.", status_code=status, code=code)
    if status == 403:
        raise BrevoKeyCannotRead("The API key can't read this data.", status_code=status, code=code)
    code_text = f", code {code}" if code else ""
    raise BrevoAPIError(f"Brevo returned HTTP {status}{code_text}.", status_code=status, code=code)
