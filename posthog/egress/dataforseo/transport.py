"""DataForSEO incarnation of the egress transport.

``dataforseo_request`` is the one way to call DataForSEO from PostHog code outside the data warehouse source: it
gates on the instance's shared account budget and records telemetry by construction. It stays credential-agnostic
like the other incarnations, so the caller passes the API login and password.
"""

import re

import requests

from posthog.egress.dataforseo.limiter import ACCOUNT_SCOPE_ID, consume_dataforseo_project_sync, consume_dataforseo_sync
from posthog.egress.dataforseo.observability import dataforseo_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient, api_url

_API_URL = "https://api.dataforseo.com"

# The budget counts one unit per request, which matches the bill only for a live endpoint: it takes one task per
# request. A task_post endpoint bills every task in the array, and pixel rankings double a live call's price.
_LIVE_PATH = re.compile(r"/v3/[a-z0-9_/]+/live(/[a-z0-9_]+)?")

type DataForSEOJSON = str | int | float | bool | None | list[DataForSEOJSON] | dict[str, DataForSEOJSON]


class DataForSEOEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable DataForSEO call was shed by the egress limiter before it was sent. The caller waits and
    retries, or records the call as not made."""


class DataForSEOProjectBudgetExhausted(DataForSEOEgressBudgetExhausted):
    """The project's daily share of the account is spent. Waiting does not help until the window moves, so the
    caller records the call as not made."""


class DataForSEOClient(EgressClient):
    """The DataForSEO incarnation of :class:`EgressClient`, for one project's share of the account. Wire it
    through :func:`dataforseo_request`."""

    observability = dataforseo_egress
    egress_domain = "dataforseo"

    def __init__(self, project_id: str) -> None:
        self._project_id = project_id

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Content-Type": "application/json"}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        # The account first: it sheds often and the project's share rarely runs out, so a shed call keeps the
        # project's unit.
        if not consume_dataforseo_sync(priority=priority, source=source):
            return False
        if not consume_dataforseo_project_sync(self._project_id, priority=priority, source=source):
            raise DataForSEOProjectBudgetExhausted("The project's daily share of the budget is spent", scope=scope)
        return True

    def _budget_exhausted_error(self, scope: str) -> DataForSEOEgressBudgetExhausted:
        return DataForSEOEgressBudgetExhausted("DataForSEO egress budget exhausted", scope=scope)


def dataforseo_request(
    method: str,
    path: str,
    *,
    login: str,
    password: str,
    source: str,
    timeout: float | tuple[float, float],
    project_id: str,
    priority: Priority = Priority.BATCH,
    json_body: list[dict[str, DataForSEOJSON]] | None = None,
    session: requests.Session | None = None,
) -> requests.Response:
    """Send one gated request to ``https://api.dataforseo.com`` + ``path``, for example
    ``/v3/serp/google/ai_mode/live/advanced``. ``json_body`` is DataForSEO's array of tasks.

    Only live endpoints with one task are accepted, so one budget unit is one billed task. ``CRITICAL`` is
    refused, because a call on that lane is never shed and would skip every budget window.
    The default lane is ``BATCH``, because every caller so far is a background run. Response handling, including
    DataForSEO's own status codes inside a 200, stays with the caller. Every request draws on the account and on
    ``project_id``'s daily share of it, retries included, so one budget holds both caps. Raises
    ``DataForSEOProjectBudgetExhausted`` when the project's share is spent, and ``DataForSEOEgressBudgetExhausted``
    when the account sheds the call. The request never follows a redirect, because the credentials would go to the
    redirect target.
    """
    if priority is Priority.CRITICAL:
        raise ValueError("These calls are billed and must be sheddable, so use NORMAL or BATCH")
    if not _LIVE_PATH.fullmatch(path):
        raise ValueError(f"The API path must be a /v3/ live endpoint, got {path!r}")
    if json_body is not None and (len(json_body) > 1 or any(task.get("calculate_rectangles") for task in json_body)):
        raise ValueError("A live call takes one task, without pixel rankings")
    return DataForSEOClient(project_id).request(
        method,
        api_url(_API_URL, path),
        source=source,
        scope=ACCOUNT_SCOPE_ID,
        priority=priority,
        timeout=timeout,
        session=session,
        auth=(login, password),
        json=json_body,
        allow_redirects=False,
        verify=True,
    )
