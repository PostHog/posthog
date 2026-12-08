"""Gated transport for the Loops REST API.

The caller sends the customer's own Loops API key. Every call is gated on the budget of that key, which PostHog jobs
holding the same key share. The customer's own sending draws on the same Loops limit, so the caller still paces
itself and backs off on a 429.
"""

from urllib.parse import urlparse

from django.conf import settings

import requests

from posthog.egress.limiter.policies import Priority
from posthog.egress.loops.limiter import consume_loops_sync
from posthog.egress.loops.observability import loops_egress
from posthog.egress.observability.observability import scope_fingerprint
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class LoopsEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable Loops call was shed by the egress limiter before it was sent, because the key's budget is spent.
    The caller backs off and retries."""


class LoopsEgressClient(EgressClient):
    observability = loops_egress
    egress_domain = "loops"
    # The key check probes a key PostHog has not accepted yet and passes no scope, so it records without drawing on a
    # budget. See ``key_check`` on ``loops_request``.
    unscoped_calls_skip_gate = True

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_loops_sync(scope, priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> LoopsEgressBudgetExhausted:
        return LoopsEgressBudgetExhausted("Loops egress budget exhausted for this API key", scope=scope)


_loops_client = LoopsEgressClient()


def loops_request(
    method: str,
    path: str,
    *,
    api_key: str,
    source: str,
    timeout: float,
    priority: Priority = Priority.BATCH,
    params: dict[str, str | int] | None = None,
    key_check: bool = False,
) -> requests.Response:
    """Send one gated request to the Loops API base plus ``path``, for example ``/v1/lists``.

    The request never follows a redirect, because the key header would go to the redirect target. Response handling,
    including a 429, stays with the caller. Raises ``LoopsEgressBudgetExhausted`` when the key's budget sheds the call.

    Pass ``key_check=True`` when the key is one the customer just typed in. The call then passes no scope and draws on
    no budget, because a fingerprint per rejected key would grow the metric registry without a bound.
    """
    if not path.startswith("/v1/"):
        raise ValueError(f"Loops API path must start with /v1/, got {path!r}")
    base_url = settings.MESSAGING_LOOPS_API_URL
    parsed = urlparse(base_url)
    # The key gives full access to the Loops account, so it only leaves PostHog over TLS. A local fake server is the
    # exception.
    if parsed.scheme != "https" and parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError("MESSAGING_LOOPS_API_URL must use https")
    return _loops_client.request(
        method,
        f"{base_url}{path}",
        source=source,
        headers={"Authorization": f"Bearer {api_key}"},
        scope=None if key_check else scope_fingerprint(api_key),
        priority=priority,
        timeout=timeout,
        params=params,
        allow_redirects=False,
    )
