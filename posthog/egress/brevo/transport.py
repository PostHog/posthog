"""Recorded transport for Brevo's API.

The customer owns the API key, and no other PostHog work draws on the same key at the same time, so these calls are
recorded but not gated. The caller honors Brevo's 429 and its rate limit headers.
"""

import requests

from posthog.egress.brevo.observability import brevo_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import RecordedEgressClient


class BrevoClient(RecordedEgressClient):
    observability = brevo_egress
    egress_domain = "brevo"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}


_brevo_client = BrevoClient()


def brevo_request(
    method: str,
    url: str,
    *,
    source: str,
    headers: dict[str, str] | None = None,
    params: dict[str, str | int] | None = None,
    priority: Priority = Priority.BATCH,
    timeout: float | tuple[float, float] | None = None,
) -> requests.Response:
    # A redirect would send the customer's key to whatever host it names.
    return _brevo_client.request(
        method,
        url,
        source=source,
        headers=headers,
        priority=priority,
        timeout=timeout,
        params=params,
        allow_redirects=False,
    )
