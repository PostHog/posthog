"""Read-only client for Mailtrap's account API, used by the provider import. See https://docs.mailtrap.io/api-docs.

Every request goes through the Mailtrap egress domain (`posthog/egress/mailtrap/`), which gates each one on the budget
of the account the token reads, so imports in different projects share Mailtrap's limits. The customer's own API calls
count against the same limits, so the client still honors a 429.

The token picks the account, so no path names one. A request only ever goes to Mailtrap's host: the client sends
`next_token` back as a parameter and never follows a URL from a response.
"""

import json
import time
from collections.abc import Iterator, Mapping
from typing import Any

import requests

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.egress.mailtrap.limiter import admission_interval_mailtrap, mailtrap_account_key, pace_seconds_mailtrap
from posthog.egress.mailtrap.transport import MailtrapEgressBudgetExhausted, mailtrap_request, mailtrap_token_scope

SUPPRESSION_PAGE_SIZE = 1000
CONTACT_PAGE_SIZE = 50
MAX_RATE_LIMIT_WAITS = 5
MAX_WAIT_SECONDS = 60
# A long import sees the odd timeout or 5xx. Retrying here keeps them from using up the whole step's retries.
MAX_TRANSIENT_RETRIES = 3
TRANSIENT_RETRY_BASE_SECONDS = 2
DEFAULT_TIMEOUT_SECONDS = 30
EGRESS_SOURCE = "messaging_provider_import"
USER_AGENT = "posthog-messaging-import/1.0"
# Templates arrive in one response with their content, so a response's size is capped while it downloads.
MAX_RESPONSE_BYTES = 50 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 64 * 1024
STALLED_CURSOR_MESSAGE = "Mailtrap sent the same page position twice, so PostHog couldn't read the rest of the {what}."


class MailtrapAPIError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class MailtrapTokenRejected(MailtrapAPIError):
    """The token is wrong, expired or deleted."""


class MailtrapAccessDenied(MailtrapAPIError):
    """Mailtrap accepts the token but its permissions don't cover this data."""


class MailtrapRateLimited(MailtrapAPIError):
    """Mailtrap, or PostHog's budget for the account, kept asking the client to wait."""


class _SlowDown(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class _Unreachable(Exception):
    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type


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
        token_check: bool = False,
    ) -> None:
        self._api_token = api_token
        self._timeout = timeout
        self._max_rate_limit_waits = max_rate_limit_waits
        self._max_transient_retries = max_transient_retries
        self._token_check = token_check
        self._scope: str | None = None
        self._account_ids: tuple[str, ...] | None = None
        self._next_request_at: dict[str, float] = {}

    def __repr__(self) -> str:
        return "MailtrapClient()"

    def rows(self, path: str, params: Mapping[str, str | int] | None = None) -> list[dict[str, Any]]:
        """An endpoint that answers with its rows at once, as a bare array or wrapped in `data`."""
        return _rows(self.get(path, params), path)

    def suppression_pages(self, after_id: str | None = None) -> Iterator[MailtrapPage]:
        """Suppressions in pages of up to 1000. Mailtrap has no next page marker, so a short page is the last."""
        seen = {after_id} if after_id else set()
        while True:
            rows = self.rows("/api/suppressions", {"last_id": after_id} if after_id else None)
            last_id = rows[-1].get("id") if rows else None
            full = len(rows) >= SUPPRESSION_PAGE_SIZE and last_id
            next_after = str(last_id) if full else None
            if next_after and next_after in seen:
                raise MailtrapAPIError(STALLED_CURSOR_MESSAGE.format(what="suppressions"))
            yield MailtrapPage(data=rows, next_after=next_after)
            if not next_after:
                return
            seen.add(next_after)
            after_id = next_after

    def contact_pages(self, after_token: str | None = None, status: str | None = None) -> Iterator[MailtrapPage]:
        token = after_token
        seen = {token} if token else set()
        while True:
            params: dict[str, str | int] = {"per_page": CONTACT_PAGE_SIZE}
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
            if next_after and next_after in seen:
                raise MailtrapAPIError(STALLED_CURSOR_MESSAGE.format(what="contacts"))
            yield MailtrapPage(data=[row for row in rows if isinstance(row, dict)], next_after=next_after)
            if not next_after:
                return
            seen.add(next_after)
            token = next_after

    def get(self, path: str, params: Mapping[str, str | int] | None = None) -> Any:
        scope = None if self._token_check else self._account_scope()
        return self._get(path, params, scope)

    def account_ids(self) -> tuple[str, ...]:
        """The accounts the token reads. An organization token reads every account in the organization."""
        if self._account_ids is None:
            rows = _rows(self._get("/api/accounts", None, None), "/api/accounts")
            self._account_ids = tuple(sorted({str(row["id"]) for row in rows if row.get("id") is not None}))
        return self._account_ids

    def _account_scope(self) -> str:
        if self._scope is None:
            ids = self.account_ids()
            # With several accounts, nothing says which one the token's reads count against.
            self._scope = ids[0] if len(ids) == 1 else mailtrap_token_scope(self._api_token)
        return self._scope

    def _get(self, path: str, params: Mapping[str, str | int] | None, scope: str | None) -> Any:
        waits = 0
        retries = 0
        while True:
            try:
                return self._attempt(path, params, scope, may_retry=retries < self._max_transient_retries)
            except _SlowDown as e:
                if waits >= self._max_rate_limit_waits:
                    raise MailtrapRateLimited(e.message, status_code=e.status_code) from None
                waits += 1
                time.sleep(min(max(self._wait_seconds(scope, path), 2**waits), MAX_WAIT_SECONDS))
            except _Unreachable as e:
                if retries >= self._max_transient_retries:
                    raise MailtrapAPIError(f"Couldn't reach Mailtrap ({e.error_type}).") from None
                retries += 1
                time.sleep(TRANSIENT_RETRY_BASE_SECONDS**retries)

    def _attempt(self, path: str, params: Mapping[str, str | int] | None, scope: str | None, may_retry: bool) -> Any:
        if scope:
            self._pace(scope, path)
        try:
            response = mailtrap_request(
                "GET",
                path,
                api_token=self._api_token,
                source=EGRESS_SOURCE,
                scope=scope,
                priority=Priority.NORMAL if self._token_check else Priority.BATCH,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                params=params,
                timeout=self._timeout,
                stream=True,
            )
        except MailtrapEgressBudgetExhausted:
            raise _SlowDown("PostHog's budget for this Mailtrap account stayed spent.") from None
        except requests.RequestException as e:
            # The exception text can hold the request's details, so only its type leaves this client.
            raise _Unreachable(type(e).__name__) from None
        if response.status_code == 429:
            response.close()
            raise _SlowDown("Mailtrap asked PostHog to slow down.", status_code=429)
        if response.status_code >= 500 and may_retry:
            response.close()
            raise _Unreachable(f"HTTP {response.status_code}")
        try:
            return _parse(response, path)
        except requests.RequestException as e:
            raise _Unreachable(type(e).__name__) from None

    def _wait_seconds(self, scope: str | None, path: str) -> float:
        if not scope:
            return 0.0
        return max(
            pace_seconds_mailtrap(scope, path, priority=Priority.BATCH),
            admission_interval_mailtrap(scope, path, priority=Priority.BATCH),
        )

    def _pace(self, scope: str, path: str) -> None:
        key = mailtrap_account_key(scope, path)
        now = time.monotonic()
        wait = max(
            self._next_request_at.get(key, 0.0) - now, pace_seconds_mailtrap(scope, path, priority=Priority.BATCH)
        )
        if wait > 0:
            time.sleep(wait)
        sent_at = now + max(wait, 0.0)
        self._next_request_at[key] = sent_at + admission_interval_mailtrap(scope, path, priority=Priority.BATCH)


def _rows(body: Any, path: str) -> list[dict[str, Any]]:
    rows = body.get("data") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        raise MailtrapAPIError(f"Mailtrap sent an unexpected response for {path}.")
    return [row for row in rows if isinstance(row, dict)]


def _parse(response: requests.Response, path: str) -> Any:
    status = response.status_code
    if status == 401:
        raise MailtrapTokenRejected("Mailtrap rejected the token.", status_code=status)
    if status == 403:
        raise MailtrapAccessDenied(f"Mailtrap refused to let this token read {path}.", status_code=status)
    if not 200 <= status < 300:
        raise MailtrapAPIError(f"Mailtrap returned HTTP {status}.", status_code=status)
    body = bytearray()
    for chunk in response.iter_content(RESPONSE_CHUNK_BYTES):
        body += chunk
        if len(body) > MAX_RESPONSE_BYTES:
            response.close()
            raise MailtrapAPIError(f"Mailtrap's response for {path} is too large for one import.", status_code=status)
    try:
        return json.loads(body)
    except ValueError:
        raise MailtrapAPIError("Mailtrap sent an unexpected response.", status_code=status) from None
