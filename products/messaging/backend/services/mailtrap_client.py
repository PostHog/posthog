"""Read-only client for Mailtrap's account API, used by the provider import. See https://docs.mailtrap.io/api-docs.

Every request goes through the Mailtrap egress domain (`posthog/egress/mailtrap/`), which gates each one on the budget
of the account the token reads, so imports in different projects share Mailtrap's limits. The customer's own API calls
count against the same limits, so the client still honors a 429.

The token picks the account, so no path names one. A request only ever goes to Mailtrap's host: the client sends
`next_token` back as a parameter and never follows a URL from a response.
"""

import time
from collections.abc import Iterator, Mapping
from typing import Any

import orjson
import requests

from posthog.dataclasses import frozen
from posthog.egress.limiter.policies import Priority
from posthog.egress.mailtrap.limiter import admission_interval_mailtrap, mailtrap_budget_key, pace_seconds_mailtrap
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
# Templates arrive in one response with their content, so a response's size is capped while it downloads. Parsing
# takes several times the response's size, so the cap stays well under what one worker can hold.
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 64 * 1024
STALLED_CURSOR_MESSAGE = "Mailtrap sent the same page position twice, so PostHog couldn't read the rest of the {what}."
BROKEN_PAGE_MESSAGE = (
    "Mailtrap sent a page of {what} without the position of the next one, so PostHog couldn't read the rest."
)
SEVERAL_ACCOUNTS_MESSAGE = (
    "This Mailtrap API token reads more than one account. Create a token for the one account you want to import."
)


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


class MailtrapResponseTooLarge(MailtrapAPIError):
    """A response past MAX_RESPONSE_BYTES, such as a template library too large for one import."""


class MailtrapSeveralAccounts(MailtrapAPIError):
    """The token reads more than one account, so nothing says which account's limits its reads count against."""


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
        # A token check runs inside a web request, so it makes one attempt and fails at once on a limit or an error.
        self._max_rate_limit_waits = 0 if token_check else max_rate_limit_waits
        self._max_transient_retries = 0 if token_check else max_transient_retries
        self._token_check = token_check
        self._account_id: str | None = None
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
            next_after = None
            if len(rows) >= SUPPRESSION_PAGE_SIZE:
                if not rows[-1].get("id"):
                    raise MailtrapAPIError(BROKEN_PAGE_MESSAGE.format(what="suppressions"))
                next_after = str(rows[-1]["id"])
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
            next_after = str(next_token) if next_token not in (None, "") else None
            if next_after and not rows:
                raise MailtrapAPIError(BROKEN_PAGE_MESSAGE.format(what="contacts"))
            if next_after and next_after in seen:
                raise MailtrapAPIError(STALLED_CURSOR_MESSAGE.format(what="contacts"))
            yield MailtrapPage(data=_objects(rows, "/api/contacts"), next_after=next_after)
            if not next_after:
                return
            seen.add(next_after)
            token = next_after

    def get(self, path: str, params: Mapping[str, str | int] | None = None) -> Any:
        return self._get(path, params, mailtrap_token_scope(self._api_token, self.account_id()))

    def account_id(self) -> str:
        """The account the token reads. A token that reads several, such as an organization token, raises
        MailtrapSeveralAccounts, because its reads would split one account's budget across tokens."""
        if self._account_id is None:
            rows = _rows(self._get("/api/accounts", None, mailtrap_token_scope(self._api_token)), "/api/accounts")
            ids = sorted({str(row["id"]) for row in rows if row.get("id") is not None})
            if len(ids) != 1:
                raise MailtrapSeveralAccounts(SEVERAL_ACCOUNTS_MESSAGE)
            self._account_id = ids[0]
        return self._account_id

    def _get(self, path: str, params: Mapping[str, str | int] | None, scope: str) -> Any:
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

    def _attempt(self, path: str, params: Mapping[str, str | int] | None, scope: str, may_retry: bool) -> Any:
        if not self._token_check:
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
        with response:
            if response.status_code == 429:
                raise _SlowDown("Mailtrap asked PostHog to slow down.", status_code=429)
            if response.status_code >= 500 and may_retry:
                raise _Unreachable(f"HTTP {response.status_code}")
            try:
                return _parse(response, path)
            except requests.RequestException as e:
                raise _Unreachable(type(e).__name__) from None

    def _wait_seconds(self, scope: str, path: str) -> float:
        return max(
            pace_seconds_mailtrap(scope, path, priority=Priority.BATCH),
            admission_interval_mailtrap(scope, path, priority=Priority.BATCH),
        )

    def _pace(self, scope: str, path: str) -> None:
        key = mailtrap_budget_key(scope, path)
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
    return _objects(rows, path)


def _objects(rows: list[Any], path: str) -> list[dict[str, Any]]:
    # Dropping a row that isn't an object could turn a full page into a short one, which reads as the last page.
    if not all(isinstance(row, dict) for row in rows):
        raise MailtrapAPIError(f"Mailtrap sent an unexpected response for {path}.")
    return rows


def _parse(response: requests.Response, path: str) -> Any:
    status = response.status_code
    if 300 <= status < 400:
        raise MailtrapAPIError(f"Mailtrap redirected the request for {path}, so PostHog didn't follow it.", status)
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
            raise MailtrapResponseTooLarge(f"Mailtrap's response for {path} is too large for one import.", status)
    try:
        # orjson parses the bytes as they are, where json would first decode them into a second, larger copy.
        return orjson.loads(body)
    except orjson.JSONDecodeError:
        raise MailtrapAPIError("Mailtrap sent an unexpected response.", status_code=status) from None
