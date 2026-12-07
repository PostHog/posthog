"""Gated transport for Mailtrap's account API.

The caller sends the customer's own token. Mailtrap meters the account behind it, so every call is gated on that
account's budget, which imports in different projects share. Traffic PostHog doesn't gate, such as the customer's own
scripts or the data warehouse Mailtrap source, counts against the same limits, so the caller still honors a 429.
"""

from collections.abc import Mapping

import requests

from posthog.egress.limiter.policies import Priority
from posthog.egress.mailtrap.limiter import consume_mailtrap_sync
from posthog.egress.mailtrap.observability import mailtrap_egress
from posthog.egress.observability.observability import scope_fingerprint
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient


class MailtrapEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable Mailtrap call was shed before it was sent, because the account's budget is spent. The caller waits
    and tries again."""


class MailtrapClient(EgressClient):
    observability = mailtrap_egress
    egress_domain = "mailtrap"
    # The token check reads a token PostHog hasn't stored, before it knows the account, so it passes no scope and
    # records without drawing on a budget.
    unscoped_calls_skip_gate = True

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_mailtrap_sync(scope, url, priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> MailtrapEgressBudgetExhausted:
        return MailtrapEgressBudgetExhausted("Mailtrap egress budget exhausted for this account", scope=scope)


_mailtrap_client = MailtrapClient()

# The account API. The sending API (`send.api.mailtrap.io`) is another host with other limits.
_API_URL = "https://mailtrap.io"


def mailtrap_token_scope(api_token: str) -> str:
    """The scope for a token that reads more than one account, hashed so the token never reaches a label."""
    return scope_fingerprint(api_token)


def mailtrap_request(
    method: str,
    path: str,
    *,
    api_token: str,
    source: str,
    scope: str | None,
    timeout: float | tuple[float, float],
    priority: Priority = Priority.BATCH,
    headers: dict[str, str] | None = None,
    params: Mapping[str, str | int] | None = None,
    stream: bool = False,
) -> requests.Response:
    """Send one request with the customer's token to ``path`` on Mailtrap's account API, such as ``/api/contacts``.
    ``scope`` is the Mailtrap account, or None for a token check.

    Raises ``MailtrapEgressBudgetExhausted`` when the account's budget sheds the call. Response handling, including a
    429, stays with the caller. The request never follows a redirect, because the token would go to the redirect target.
    """
    if not path.startswith("/api/"):
        raise ValueError(f"Mailtrap API path must start with /api/, got {path!r}")
    return _mailtrap_client.request(
        method,
        f"{_API_URL}{path}",
        source=source,
        headers={**(headers or {}), "Api-Token": api_token},
        scope=scope,
        priority=priority,
        params=params,
        timeout=timeout,
        stream=stream,
        allow_redirects=False,
    )
