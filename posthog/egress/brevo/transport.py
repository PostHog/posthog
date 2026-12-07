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

_API_URL = "https://api.brevo.com/v3"


def brevo_request(
    method: str,
    path: str,
    *,
    api_key: str,
    source: str,
    timeout: float | tuple[float, float],
    headers: dict[str, str] | None = None,
    params: dict[str, str | int] | None = None,
    priority: Priority = Priority.BATCH,
    stream: bool = False,
) -> requests.Response:
    """Send one recorded request to Brevo's API base plus `path`, for example `/contacts`.

    The key only goes to Brevo's API host, and the request never follows a redirect, because the key header would go to
    the redirect target. Response handling, including a 429, stays with the caller.
    """
    if not path.startswith("/"):
        raise ValueError(f"Brevo API path must start with /, got {path!r}")
    return _brevo_client.request(
        method,
        f"{_API_URL}{path}",
        source=source,
        headers={**(headers or {}), "api-key": api_key},
        priority=priority,
        timeout=timeout,
        params=params,
        allow_redirects=False,
        stream=stream,
    )
