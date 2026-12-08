"""Gated transport for Mailtrap's account API.

The caller sends the customer's own token. Mailtrap meters the account behind it, so every call is gated on that
account's budget, which imports in different projects share. Traffic PostHog doesn't gate, such as the customer's own
scripts or the data warehouse Mailtrap source, counts against the same limits, so the caller still honors a 429.
"""

from collections.abc import Mapping
from typing import Any

import requests

from posthog.egress.limiter.policies import Priority
from posthog.egress.mailtrap.limiter import (
    consume_mailtrap_sync,
    mailtrap_api_path,
    mailtrap_scope,
    mailtrap_scope_account,
)
from posthog.egress.mailtrap.observability import mailtrap_egress
from posthog.egress.observability.observability import scope_fingerprint
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient


class MailtrapEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable Mailtrap call was shed before it was sent, because the account's budget is spent. The caller waits
    and tries again."""


class MailtrapClient(EgressClient):
    observability = mailtrap_egress
    egress_domain = "mailtrap"

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_mailtrap_sync(scope, url, priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> MailtrapEgressBudgetExhausted:
        return MailtrapEgressBudgetExhausted("Mailtrap egress budget exhausted for this account", scope=scope)

    def _record_response(self, response: requests.Response, *, scope: str | None, **labels: Any) -> None:
        super()._record_response(response, scope=_metrics_scope(scope), **labels)

    def _record_exception(self, *, scope: str | None, **labels: Any) -> None:
        super()._record_exception(scope=_metrics_scope(scope), **labels)


class _NoRedirectSession(requests.Session):
    # With redirects off, requests still prepares the next request of a 3xx, and reads the whole redirect body to do
    # it. That read happens before the caller can check the status or cap the download.
    def get_redirect_target(self, resp: requests.Response) -> None:
        return None


_mailtrap_client = MailtrapClient()

# The account API. The sending API (`send.api.mailtrap.io`) is another host with other limits.
_API_URL = "https://mailtrap.io"


# Every call made before the token's account is known records under this one scope. A series per submitted token would
# let anyone add series by sending made-up tokens.
_TOKEN_METRICS_SCOPE = "token"


def mailtrap_token_scope(api_token: str, account_id: str | None = None) -> str:
    """The scope for a call with ``api_token`` that reads ``account_id``, or None while the account isn't known. The
    token is hashed, so it never reaches a limiter key."""
    return mailtrap_scope(account_id, scope_fingerprint(api_token))


def _metrics_scope(scope: str | None) -> str | None:
    return (mailtrap_scope_account(scope) or _TOKEN_METRICS_SCOPE) if scope else scope


def mailtrap_request(
    method: str,
    path: str,
    *,
    api_token: str,
    source: str,
    scope: str,
    timeout: float | tuple[float, float],
    priority: Priority = Priority.BATCH,
    headers: dict[str, str] | None = None,
    params: Mapping[str, str | int] | None = None,
    stream: bool = False,
) -> requests.Response:
    """Send one request with the customer's token to ``path`` on Mailtrap's account API, such as ``/api/contacts``.
    ``scope`` comes from ``mailtrap_token_scope``.

    Raises ``MailtrapEgressBudgetExhausted`` when the account's budget sheds the call. Response handling, including a
    429, stays with the caller. The request never follows a redirect, because the token would go to the redirect target,
    and a redirect's body stays unread until the caller reads it.
    """
    url = f"{_API_URL}{mailtrap_api_path(path)}"
    with _NoRedirectSession() as session:
        return _mailtrap_client.request(
            method,
            url,
            source=source,
            headers={**(headers or {}), "Api-Token": api_token},
            scope=scope,
            priority=priority,
            params=params,
            timeout=timeout,
            stream=stream,
            allow_redirects=False,
            session=session,
        )
