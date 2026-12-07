"""Read-only client for the Loops API, used by the provider import. See https://loops.so/docs/api-reference/intro.

Calls go through the gated `loops` egress domain, so imports that hold the same key share one budget. The customer's own
sending shares the Loops limit too, so the import also paces itself at half of the content endpoints' documented limit
and waits out a 429.
"""

import math
import time
from collections.abc import Iterator
from typing import Any

import requests

from posthog.dataclasses import frozen
from posthog.egress.loops import LoopsEgressBudgetExhausted, loops_request

SOURCE = "messaging_provider_import"
# Each email costs a request, so a smaller page shows progress sooner. Loops takes 10 to 50.
PAGE_SIZE = 20
# Loops allows 60 requests a minute on its content endpoints, which most import requests are. Other endpoints allow 10
# a second, and the import makes one or two calls to them.
REQUESTS_PER_SECOND = 0.5
MAX_RATE_LIMIT_WAITS = 6
MAX_RATE_LIMIT_WAIT_SECONDS = 120
MAX_TRANSIENT_RETRIES = 3
TRANSIENT_RETRY_BASE_SECONDS = 2
DEFAULT_TIMEOUT_SECONDS = 30
# A shed means PostHog's budget for the key is spent, not that Loops failed, so the client waits for room instead of
# spending a retry. The waits cover two budget windows.
BUDGET_WAIT_SECONDS = 5
MAX_BUDGET_WAITS = 24


class LoopsAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LoopsKeyRejected(LoopsAPIError):
    """The key is wrong, revoked, or not allowed to read this data."""


class LoopsRateLimited(LoopsAPIError):
    """Loops kept answering 429 after the client waited."""


@frozen
class LoopsPage:
    data: list[dict[str, Any]]
    # None on the last page.
    next_cursor: str | None


class _Pace:
    def __init__(self, per_second: float) -> None:
        self._interval = 1 / per_second
        self._next_at = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        if now < self._next_at:
            time.sleep(self._next_at - now)
        self._next_at = max(now, self._next_at) + self._interval


class LoopsClient:
    def __init__(
        self,
        api_key: str,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
        max_rate_limit_waits: int = MAX_RATE_LIMIT_WAITS,
        key_check: bool = False,
    ) -> None:
        self._api_key = api_key
        self._timeout = timeout
        self._max_rate_limit_waits = max_rate_limit_waits
        self._key_check = key_check
        self._pace = _Pace(REQUESTS_PER_SECOND)

    def __repr__(self) -> str:
        return "LoopsClient()"

    def check_access(self) -> None:
        self.get("/v1/api-key")

    def check_content_access(self) -> None:
        self.get("/v1/transactional-emails", {"perPage": 10})

    def pages(self, path: str, cursor: str | None = None) -> Iterator[LoopsPage]:
        seen: set[str] = set()
        while True:
            params: dict[str, str | int] = {"perPage": PAGE_SIZE}
            if cursor:
                params["cursor"] = cursor
            body = self.get(path, params)
            data = body.get("data") if isinstance(body, dict) else None
            pagination = body.get("pagination") if isinstance(body, dict) else None
            if not isinstance(data, list) or not isinstance(pagination, dict):
                raise LoopsAPIError(f"Loops sent an unexpected response for {path}.")
            next_cursor = pagination.get("nextCursor")
            next_cursor = str(next_cursor) if next_cursor else None
            # Stopping here would mark the step done with emails left unread, so the run fails and can resume instead.
            if next_cursor and (not data or next_cursor in seen):
                raise LoopsAPIError(f"Loops stopped moving to the next page of {path}. Import again later.")
            yield LoopsPage(data=[row for row in data if isinstance(row, dict)], next_cursor=next_cursor)
            if next_cursor is None:
                return
            seen.add(next_cursor)
            cursor = next_cursor

    def get(self, path: str, params: dict[str, str | int] | None = None) -> Any:
        waits = 0
        budget_waits = 0
        # A client that doesn't wait out a rate limit, like the key check, doesn't retry either.
        retries_left = MAX_TRANSIENT_RETRIES if self._max_rate_limit_waits else 0
        while True:
            self._pace.wait()
            try:
                response = loops_request(
                    "GET",
                    path,
                    api_key=self._api_key,
                    source=SOURCE,
                    timeout=self._timeout,
                    params=params,
                    key_check=self._key_check,
                )
            except LoopsEgressBudgetExhausted:
                if budget_waits >= MAX_BUDGET_WAITS:
                    raise LoopsRateLimited("PostHog's budget for this Loops key stayed spent.") from None
                time.sleep(BUDGET_WAIT_SECONDS)
                budget_waits += 1
                continue
            except requests.RequestException as e:
                if retries_left:
                    time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (MAX_TRANSIENT_RETRIES - retries_left + 1))
                    retries_left -= 1
                    continue
                # The exception text can hold the request's details, so only its type leaves this function.
                raise LoopsAPIError(f"Couldn't reach Loops ({type(e).__name__}).") from None
            if response.status_code == 429:
                if waits >= self._max_rate_limit_waits:
                    raise LoopsRateLimited("Loops asked PostHog to slow down.", status_code=429)
                time.sleep(_rate_limit_wait_seconds(response, waits))
                waits += 1
                continue
            if response.status_code >= 500 and retries_left:
                time.sleep(TRANSIENT_RETRY_BASE_SECONDS ** (MAX_TRANSIENT_RETRIES - retries_left + 1))
                retries_left -= 1
                continue
            return _parse(response)


def _rate_limit_wait_seconds(response: requests.Response, waits: int) -> float:
    """Loops documents no wait time for a 429, so without a `Retry-After` the wait doubles each time."""
    try:
        seconds = float(response.headers["retry-after"])
    except (KeyError, ValueError):
        seconds = float(2**waits)
    if not math.isfinite(seconds):
        seconds = float(2**waits)
    return min(max(seconds, 0.0), MAX_RATE_LIMIT_WAIT_SECONDS)


def _parse(response: requests.Response) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = None
    status = response.status_code
    if response.ok:
        if not isinstance(body, dict | list):
            raise LoopsAPIError("Loops sent a response PostHog couldn't read.", status_code=status)
        return body
    if status in (401, 403):
        raise LoopsKeyRejected("Loops rejected the API key.", status_code=status)
    raise LoopsAPIError(f"Loops returned HTTP {status}.", status_code=status)
