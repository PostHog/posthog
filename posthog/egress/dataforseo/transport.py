"""DataForSEO incarnation of the egress transport.

``dataforseo_request`` is the one way to call DataForSEO from PostHog code outside the data warehouse source: it
gates on the instance's shared account budget and records telemetry by construction. It stays credential-agnostic
like the other incarnations, so the caller passes the API login and password.
"""

import requests

from posthog.egress.dataforseo.limiter import ACCOUNT_SCOPE_ID, consume_dataforseo_sync
from posthog.egress.dataforseo.observability import dataforseo_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient

DATAFORSEO_API_URL = "https://api.dataforseo.com"

type DataForSEOJSON = str | int | float | bool | None | list[DataForSEOJSON] | dict[str, DataForSEOJSON]


class DataForSEOEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable DataForSEO call was shed by the egress limiter before it was sent. The caller waits and
    retries, or records the call as not made."""


class DataForSEOClient(EgressClient):
    """The DataForSEO incarnation of :class:`EgressClient`. Stateless, so one shared instance serves every
    caller; wire it through :func:`dataforseo_request`."""

    observability = dataforseo_egress
    egress_domain = "dataforseo"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Content-Type": "application/json"}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_dataforseo_sync(priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> DataForSEOEgressBudgetExhausted:
        return DataForSEOEgressBudgetExhausted("DataForSEO egress budget exhausted", scope=scope)


_dataforseo_client = DataForSEOClient()


def dataforseo_request(
    method: str,
    path: str,
    *,
    login: str,
    password: str,
    source: str,
    timeout: float | tuple[float, float],
    priority: Priority = Priority.BATCH,
    json_body: list[dict[str, DataForSEOJSON]] | None = None,
    session: requests.Session | None = None,
) -> requests.Response:
    """Send one gated request to ``DATAFORSEO_API_URL + path``, for example
    ``/v3/serp/google/ai_mode/live/advanced``. ``json_body`` is DataForSEO's array of tasks.

    The default lane is ``BATCH``, because every caller so far is a background run. Response handling, including
    DataForSEO's own status codes inside a 200, stays with the caller. Raises ``DataForSEOEgressBudgetExhausted``
    when the budget sheds the call. The request never follows a redirect, because the credentials would go to the
    redirect target.
    """
    if not path.startswith("/v3/"):
        raise ValueError(f"DataForSEO API path must start with /v3/, got {path!r}")
    return _dataforseo_client.request(
        method,
        f"{DATAFORSEO_API_URL}{path}",
        source=source,
        scope=ACCOUNT_SCOPE_ID,
        priority=priority,
        timeout=timeout,
        session=session,
        auth=(login, password),
        json=json_body,
        allow_redirects=False,
    )
