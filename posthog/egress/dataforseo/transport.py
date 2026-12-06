"""DataForSEO incarnation of the egress transport.

``dataforseo_request`` is the one way to call DataForSEO from PostHog code outside the data warehouse source: it
gates on the instance's shared account budget and records telemetry by construction. It stays credential-agnostic
like the other incarnations, so the caller passes the API login and password.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager

import requests

from posthog.egress.dataforseo.limiter import ACCOUNT_IN_FLIGHT, ACCOUNT_SCOPE_ID, consume_dataforseo_sync
from posthog.egress.dataforseo.observability import dataforseo_egress
from posthog.egress.limiter.in_flight import in_flight_slot
from posthog.egress.limiter.policies import DEFAULT_RESERVE, Priority
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient

DATAFORSEO_API_URL = "https://api.dataforseo.com"

# The budget counts one unit per request, which matches the bill only for a live endpoint: it takes one task per
# request. A task_post endpoint bills every task in the array, and pixel rankings double a live call's price.
_LIVE_PATH = re.compile(r"/v3/[a-z0-9_/]+/live(/[a-z0-9_]+)?")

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

    @contextmanager
    def _in_flight_slot(self, scope: str | None, priority: Priority) -> Iterator[None]:
        with in_flight_slot(ACCOUNT_IN_FLIGHT, hold_back=DEFAULT_RESERVE.get(priority, 0.0)) as granted:
            if not granted:
                raise self._budget_exhausted_error(ACCOUNT_SCOPE_ID)
            yield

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

    Only live endpoints with one task are accepted, so one budget unit is one billed task. ``CRITICAL`` is
    refused, because a call on that lane is never shed and would skip every budget window.
    The default lane is ``BATCH``, because every caller so far is a background run. Response handling, including
    DataForSEO's own status codes inside a 200, stays with the caller. Raises ``DataForSEOEgressBudgetExhausted``
    when the budget sheds the call. The request never follows a redirect, because the credentials would go to the
    redirect target.
    """
    if priority is Priority.CRITICAL:
        raise ValueError("These calls are billed and must be sheddable, so use NORMAL or BATCH")
    if not _LIVE_PATH.fullmatch(path):
        raise ValueError(f"The API path must be a /v3/ live endpoint, got {path!r}")
    if json_body is not None and (len(json_body) > 1 or any(task.get("calculate_rectangles") for task in json_body)):
        raise ValueError("A live call takes one task, without pixel rankings")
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
