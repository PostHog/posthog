"""Recorded transport for the Braze REST API.

The caller sends the customer's own REST API key. Braze meters each workspace, and the key is the only identity PostHog
sees, so calls are recorded but not gated. The caller paces itself and backs off on a 429.
"""

from collections.abc import Mapping, Sequence

from django.conf import settings

import requests

from posthog.egress.braze.observability import braze_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import RecordedEgressClient

# Each Braze instance and its REST host. A key works only on the instance its workspace lives on.
BRAZE_INSTANCES: Mapping[str, str] = {
    "US-01": "rest.iad-01.braze.com",
    "US-02": "rest.iad-02.braze.com",
    "US-03": "rest.iad-03.braze.com",
    "US-04": "rest.iad-04.braze.com",
    "US-05": "rest.iad-05.braze.com",
    "US-06": "rest.iad-06.braze.com",
    "US-07": "rest.iad-07.braze.com",
    "US-08": "rest.iad-08.braze.com",
    "US-10": "rest.us-10.braze.com",
    "EU-01": "rest.fra-01.braze.eu",
    "EU-02": "rest.fra-02.braze.eu",
    "AU-01": "rest.au-01.braze.com",
    "ID-01": "rest.id-01.braze.com",
    "JP-01": "rest.jp-01.braze.com",
    "KR-01": "rest.kr-01.braze.com",
}


# Braze reads scalar values and lists of identifiers, both as query parameters and in JSON bodies.
BrazeValues = Mapping[str, str | int | Sequence[str]]


class BrazeEgressClient(RecordedEgressClient):
    observability = braze_egress
    egress_domain = "braze"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}


_braze_client = BrazeEgressClient()


def braze_base_url(instance: str) -> str:
    """The REST base URL of a Braze instance. Raises KeyError for an instance Braze doesn't have."""
    host = BRAZE_INSTANCES[instance]
    override = settings.MESSAGING_BRAZE_API_URL
    return override.rstrip("/") if override else f"https://{host}"


def braze_request(
    method: str,
    path: str,
    *,
    instance: str,
    api_key: str,
    source: str,
    timeout: float,
    params: BrazeValues | None = None,
    json: BrazeValues | None = None,
    priority: Priority = Priority.BATCH,
) -> requests.Response:
    """Send one recorded request to ``path`` on the Braze instance, for example ``/segments/list``.

    Only instances in BRAZE_INSTANCES are reachable, so a caller can't send the key to another host. The request never
    follows a redirect, because the key header would go to the redirect target. Response handling, including a 429,
    stays with the caller.
    """
    if not path.startswith("/") or "//" in path:
        raise ValueError(f"Braze API path must be absolute, got {path!r}")
    return _braze_client.request(
        method,
        f"{braze_base_url(instance)}{path}",
        source=source,
        headers={"Authorization": f"Bearer {api_key}"},
        priority=priority,
        timeout=timeout,
        params=params,
        json=json,
        allow_redirects=False,
    )
