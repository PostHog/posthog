"""Recorded transport for the Loops REST API.

The caller sends the customer's own Loops API key. Loops meters each Loops team, and the key is the only identity
PostHog sees, so calls are recorded but not gated. The caller paces itself and backs off on a 429.
"""

from django.conf import settings

import requests

from posthog.egress.limiter.policies import Priority
from posthog.egress.loops.observability import loops_egress
from posthog.egress.transport.transport import RecordedEgressClient


class LoopsEgressClient(RecordedEgressClient):
    observability = loops_egress
    egress_domain = "loops"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}


_loops_client = LoopsEgressClient()


def loops_request(
    method: str,
    path: str,
    *,
    api_key: str,
    source: str,
    timeout: float,
    params: dict[str, str | int] | None = None,
) -> requests.Response:
    """Send one recorded request to the Loops API base plus ``path``, for example ``/v1/lists``.

    The request never follows a redirect, because the key header would go to the redirect target. Response handling,
    including a 429, stays with the caller.
    """
    if not path.startswith("/v1/"):
        raise ValueError(f"Loops API path must start with /v1/, got {path!r}")
    base_url = settings.MESSAGING_LOOPS_API_URL
    return _loops_client.request(
        method,
        f"{base_url}{path}",
        source=source,
        headers={"Authorization": f"Bearer {api_key}"},
        priority=Priority.BATCH,
        timeout=timeout,
        params=params,
        allow_redirects=False,
    )
