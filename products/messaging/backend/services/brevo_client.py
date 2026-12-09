"""Read-only client for Brevo's API v3, used by the provider import. See https://developers.brevo.com/reference.

Requests go through the recorded `posthog/egress/brevo` domain. The customer owns the key, so the domain doesn't gate
calls, and this client honors Brevo's limits itself: it waits out a 429, and it waits for the window to reset when a
response says none of the limit is left. Brevo limits some endpoints to 100 requests an hour, so a reset can be an hour
away. A wait longer than MAX_RATE_LIMIT_WAIT_SECONDS raises BrevoRateLimited instead, so the step stops and retries
from its saved page rather than holding a worker. See https://developers.brevo.com/docs/api-limits.
"""

import re
import json
import math
import time
from collections.abc import Iterator
from typing import Any

import requests

from posthog.dataclasses import frozen
from posthog.egress.brevo import brevo_request

# The fastest Brevo allows on any endpoint an import reads is 10 requests a second, on the contacts endpoints.
REQUESTS_PER_SECOND = 5
MAX_RATE_LIMIT_WAITS = 5
MAX_RATE_LIMIT_WAIT_SECONDS = 60
# A long import sees the odd timeout or 5xx. Retrying here keeps them from using up the whole step's retries.
MAX_TRANSIENT_RETRIES = 3
TRANSIENT_RETRY_BASE_SECONDS = 2
DEFAULT_TIMEOUT_SECONDS = 60
# A page holds at most a few thousand records, so a response this large is not one PostHog can import.
MAX_RESPONSE_BYTES = 100 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 1024 * 1024
EGRESS_SOURCE = "messaging_provider_import"
USER_AGENT = "posthog-messaging-import/1.0"
CONSENT_GROUPS_OFF_CODE = "CONSENT_GROUP_NOT_ENABLED"
# Brevo's error codes are short names such as `document_not_found`. Anything else stays out of the message.
_ERROR_CODE = re.compile(r"[A-Za-z_]{1,64}")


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
    """Brevo kept answering 429, or its limit resets later than the client waits."""

    def __init__(self, message: str, status_code: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message, status_code=status_code)
        # Seconds until Brevo's limit resets, when Brevo said.
        self.retry_after = retry_after


class BrevoResponseTooLarge(BrevoAPIError):
    """A response past MAX_RESPONSE_BYTES. Reading it again finds the same size."""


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
        first = True
        while True:
            body = self.get(path, {**sort, **(params or {}), "limit": limit, "offset": offset})
            items = body.get(items_key, [])
            # Brevo leaves the list out of an empty response.
            if items is None:
                items = []
            if not isinstance(items, list):
                raise BrevoAPIError(f"Brevo sent an unexpected response for {path}.")
            total = body.get(total_key)
            if first and not items and isinstance(total, int) and total > offset:
                raise BrevoAPIError(f"Brevo sent no records for {path} while counting {total}.")
            first = False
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
                    path,
                    api_key=self._api_key,
                    source=EGRESS_SOURCE,
                    params=params,
                    headers={"User-Agent": USER_AGENT},
                    timeout=self._timeout,
                    stream=True,
                )
            except requests.RequestException as e:
                # An error that carries a response, such as a refused redirect, gets the same answer every time.
                if retries_left and e.response is None:
                    time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (MAX_TRANSIENT_RETRIES - retries_left + 1))
                    retries_left -= 1
                    continue
                # The exception text can hold the request's details, so only its type leaves this function.
                raise BrevoAPIError(f"Couldn't reach Brevo ({type(e).__name__}).") from None
            if response.status_code == 429 or (response.status_code >= 500 and retries_left):
                # A response that is retried is never read, so its connection goes back now.
                response.close()
            if response.status_code == 429:
                reset = _reset_seconds(response, waits)
                if waits >= self._max_rate_limit_waits or reset > MAX_RATE_LIMIT_WAIT_SECONDS:
                    raise BrevoRateLimited("Brevo asked PostHog to slow down.", status_code=429, retry_after=reset)
                time.sleep(reset)
                waits += 1
                continue
            if response.status_code >= 500 and retries_left:
                time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (MAX_TRANSIENT_RETRIES - retries_left + 1))
                retries_left -= 1
                continue
            if self._max_rate_limit_waits and _header_number(response, "x-sib-ratelimit-remaining") == 0:
                # The next request in this window would get a 429, so it waits for the reset instead.
                self._next_request_at = max(self._next_request_at, time.monotonic() + _reset_seconds(response, 0))
            with response:
                return _parse(response, path)

    def _pace(self) -> None:
        now = time.monotonic()
        if self._next_request_at - now > MAX_RATE_LIMIT_WAIT_SECONDS:
            raise BrevoRateLimited("Brevo's limit is used up.", retry_after=self._next_request_at - now)
        if now < self._next_request_at:
            time.sleep(self._next_request_at - now)
        self._next_request_at = max(now, self._next_request_at) + 1 / REQUESTS_PER_SECOND


def _header_number(response: requests.Response, name: str) -> float | None:
    try:
        number = float(response.headers[name])
    except (KeyError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _reset_seconds(response: requests.Response, waits: int) -> float:
    """Brevo gives the time left in the window in `x-sib-ratelimit-reset`. Without it the wait doubles each time."""
    seconds = _header_number(response, "x-sib-ratelimit-reset")
    if seconds is None:
        seconds = _header_number(response, "retry-after")
    if seconds is None:
        seconds = float(2**waits)
    # A day is past any window Brevo has, so a larger number is a mistake.
    return min(max(seconds, 1.0), 24 * 60 * 60.0)


def _read(response: requests.Response, path: str) -> bytes:
    body = bytearray()
    try:
        for chunk in response.iter_content(RESPONSE_CHUNK_BYTES):
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise BrevoResponseTooLarge(f"Brevo's response for {path} is larger than one import takes.")
    except requests.RequestException as e:
        raise BrevoAPIError(f"Couldn't read Brevo's response ({type(e).__name__}).") from None
    return bytes(body)


def _parse(response: requests.Response, path: str) -> dict[str, Any]:
    try:
        body = json.loads(_read(response, path))
    except ValueError:
        body = None
    status = response.status_code
    # A redirect isn't followed, and its body isn't the data.
    if 200 <= status < 300:
        # Brevo answers 204 with no body for some empty results.
        if body is None and status == 204:
            return {}
        if not isinstance(body, dict):
            raise BrevoAPIError("Brevo sent a response PostHog couldn't read.", status_code=status)
        return body
    raw_code = body.get("code") if isinstance(body, dict) else None
    code = raw_code if isinstance(raw_code, str) and _ERROR_CODE.fullmatch(raw_code) else None
    if status == 401:
        raise BrevoKeyRejected("Brevo rejected the API key.", status_code=status, code=code)
    if status == 403 and code == CONSENT_GROUPS_OFF_CODE:
        raise BrevoFeatureOff("Consent groups are off in this Brevo account.", status_code=status, code=code)
    if status == 403:
        raise BrevoKeyCannotRead("The API key can't read this data.", status_code=status, code=code)
    code_text = f", code {code}" if code else ""
    raise BrevoAPIError(f"Brevo returned HTTP {status}{code_text}.", status_code=status, code=code)
