"""Recorded transport for the Notion REST API.

The caller sends the customer's own Notion token, and Notion meters each connection and each workspace
on a budget that depends on the customer's plan. PostHog cannot see that plan or the other traffic on
the workspace, so these calls are recorded but not gated. The caller paces itself and waits for
``Retry-After`` on a 429.
"""

import requests

from posthog.egress.notion.observability import notion_egress
from posthog.egress.transport.transport import RecordedEgressClient

NOTION_API_URL = "https://api.notion.com"

type NotionJSON = str | int | float | bool | None | list[NotionJSON] | dict[str, NotionJSON]


class NotionClient(RecordedEgressClient):
    observability = notion_egress
    egress_domain = "notion"


_notion_client = NotionClient()


def notion_request(
    method: str,
    path: str,
    *,
    token: str,
    notion_version: str,
    source: str,
    params: dict[str, str | int] | None = None,
    json_body: dict[str, NotionJSON] | None = None,
    timeout: float | tuple[float, float] | None = None,
    session: requests.Session | None = None,
    stream: bool = False,
) -> requests.Response:
    """Send one recorded request to ``NOTION_API_URL + path``, for example ``/v1/search``.

    The caller picks ``notion_version`` because the version decides the response shape that the
    caller parses. Response handling, including a 429, stays with the caller.
    """
    # No scope: the token belongs to a customer, and a per-customer label value would add a series per customer.
    return _notion_client.request(
        method,
        f"{NOTION_API_URL}{path}",
        source=source,
        headers={"Authorization": f"Bearer {token}", "Notion-Version": notion_version},
        params=params,
        json=json_body,
        timeout=timeout,
        session=session,
        stream=stream,
    )


def notion_retry_after_seconds(response: requests.Response) -> int | None:
    """The wait that Notion asks for on a 429, from ``Retry-After``, which Notion documents as whole seconds."""
    value = response.headers.get("Retry-After")
    if value is None or not value.strip().isdigit():
        return None
    return int(value)
