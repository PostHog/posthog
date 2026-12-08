"""Gated transport for the Customer.io App API.

The caller sends the customer's own App API key. Every call is gated on that key's budget, which PostHog jobs holding
the same key share. The customer's own App API traffic draws on the same Customer.io limit, so the caller still
backs off on a 429.
"""

import re
from typing import Literal

import requests

from posthog.egress.customerio.limiter import consume_customerio_sync, customerio_wait_seconds
from posthog.egress.customerio.observability import customerio_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.observability.observability import scope_fingerprint
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient

CustomerIORegion = Literal["us", "eu"]

_API_URLS: dict[CustomerIORegion, str] = {
    "us": "https://api.customer.io/v1",
    "eu": "https://beta-api-eu.customer.io/v1",
}
# Plain segments only, so no dot segment, encoded character or query can reach an endpoint other than the one named.
_API_PATH = re.compile(r"(?:/[A-Za-z0-9_-]+)+")


class CustomerIOEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable Customer.io call was shed before it was sent, because the key's budget is spent. The caller waits
    and tries again."""


class CustomerIOEgressClient(EgressClient):
    observability = customerio_egress
    egress_domain = "customerio"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_customerio_sync(scope, priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> CustomerIOEgressBudgetExhausted:
        return CustomerIOEgressBudgetExhausted("Customer.io egress budget exhausted for this API key", scope=scope)


_customerio_client = CustomerIOEgressClient()


def customerio_pace_seconds(api_key: str, *, priority: Priority = Priority.BATCH) -> float:
    """Seconds to wait before the next call with ``api_key``. Advisory: the gate still decides."""
    return customerio_wait_seconds(scope_fingerprint(api_key), priority=priority)


def customerio_request(
    method: str,
    path: str,
    *,
    api_key: str,
    region: CustomerIORegion,
    source: str,
    timeout: float | tuple[float, float],
    priority: Priority = Priority.BATCH,
    params: dict[str, str | int] | None = None,
    json: dict[str, list[str]] | None = None,
) -> requests.Response:
    """Send one gated request to ``path`` on the App API of the key's region, for example ``/customers/attributes``.

    The request never follows a redirect, because the key header would go to the redirect target. Response handling,
    including a 429 or a 3xx, stays with the caller. Raises ``CustomerIOEgressBudgetExhausted`` when the key's budget
    sheds the call.
    """
    if not _API_PATH.fullmatch(path):
        raise ValueError(f"Customer.io API path must be plain segments, got {path!r}")
    return _customerio_client.request(
        method,
        f"{_API_URLS[region]}{path}",
        source=source,
        headers={"Authorization": f"Bearer {api_key}"},
        scope=scope_fingerprint(api_key),
        priority=priority,
        timeout=timeout,
        params=params,
        json=json,
        allow_redirects=False,
    )
