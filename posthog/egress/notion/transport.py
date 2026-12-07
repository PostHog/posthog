"""Gated transport for the Notion REST API.

The caller sends the customer's own Notion token. Notion meters each connection, so every call is
gated on the budget of the connection behind that token, which PostHog jobs holding the same token
share. Notion also meters each workspace on a limit that counts traffic PostHog cannot see, so the
caller still paces itself and waits for ``Retry-After`` on a 429.
"""

import requests

from posthog.egress.limiter.policies import Priority
from posthog.egress.notion.limiter import consume_notion_sync
from posthog.egress.notion.observability import notion_egress
from posthog.egress.observability.observability import scope_fingerprint
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient, api_url

_API_URL = "https://api.notion.com"

type NotionJSON = str | int | float | bool | None | list[NotionJSON] | dict[str, NotionJSON]


class NotionEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable Notion call was shed by the egress limiter before it was sent, because the
    connection's budget is spent. The caller backs off and retries."""


class NotionClient(EgressClient):
    observability = notion_egress
    egress_domain = "notion"
    # The token check probes a token PostHog has not stored yet and passes no scope, so it records
    # without drawing on a budget. See ``token_check`` on ``notion_request``.
    unscoped_calls_skip_gate = True

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_notion_sync(scope, priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> NotionEgressBudgetExhausted:
        return NotionEgressBudgetExhausted("Notion egress budget exhausted for this connection", scope=scope)


_notion_client = NotionClient()


def notion_request(
    method: str,
    path: str,
    *,
    token: str,
    notion_version: str,
    source: str,
    priority: Priority,
    timeout: float | tuple[float, float],
    params: dict[str, str | int] | None = None,
    json_body: dict[str, NotionJSON] | None = None,
    session: requests.Session | None = None,
    stream: bool = False,
    token_check: bool = False,
) -> requests.Response:
    """Send one gated request to ``https://api.notion.com`` + ``path``, for example ``/v1/search``.

    The caller picks ``notion_version`` because the version decides the response shape that the
    caller parses. Response handling, including a 429, stays with the caller. Raises
    ``NotionEgressBudgetExhausted`` when the connection's budget sheds the call.

    The request never follows a redirect, because the token header would go to the redirect target.

    Pass ``token_check=True`` when the token is a candidate PostHog has not stored yet. The call then
    passes no scope, records under an empty one and draws on no budget, like GitLab's integration
    probe. A fingerprint per rejected token would grow the metric registry without a bound, and one
    fixed scope would let a caller who submits bogus tokens spend every tenant's check budget.
    """
    if not path.startswith("/v1/"):
        raise ValueError(f"Notion API path must start with /v1/, got {path!r}")
    return _notion_client.request(
        method,
        api_url(_API_URL, path),
        source=source,
        headers={"Authorization": f"Bearer {token}", "Notion-Version": notion_version},
        scope=None if token_check else scope_fingerprint(token),
        priority=priority,
        params=params,
        json=json_body,
        timeout=timeout,
        session=session,
        stream=stream,
        allow_redirects=False,
    )


def notion_retry_after_seconds(response: requests.Response) -> int | None:
    """The wait that Notion asks for on a 429, from ``Retry-After``, which Notion documents as whole seconds."""
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    # str.isdigit also accepts characters such as "²" that int() refuses.
    if not (value.isascii() and value.isdigit()):
        return None
    return int(value)
