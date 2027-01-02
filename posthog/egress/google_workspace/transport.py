from enum import StrEnum
from typing import Any

import requests

from posthog.egress.google_workspace.limiter import consume_google_workspace_sync
from posthog.egress.google_workspace.observability import google_workspace_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient, api_url

_GMAIL_API_URL = "https://gmail.googleapis.com/gmail"
_CALENDAR_API_URL = "https://www.googleapis.com/calendar"


class GoogleWorkspaceApi(StrEnum):
    GMAIL = "gmail"
    CALENDAR = "calendar"


_API_URLS = {GoogleWorkspaceApi.GMAIL: _GMAIL_API_URL, GoogleWorkspaceApi.CALENDAR: _CALENDAR_API_URL}


class GoogleWorkspaceEgressBudgetExhausted(EgressBudgetExhausted):
    pass


class GoogleWorkspaceClient(EgressClient):
    observability = google_workspace_egress
    egress_domain = "google_workspace"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_google_workspace_sync(scope, priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> GoogleWorkspaceEgressBudgetExhausted:
        return GoogleWorkspaceEgressBudgetExhausted("Google Workspace egress budget exhausted")


_google_workspace_client = GoogleWorkspaceClient()


def google_workspace_request(
    method: str,
    path: str,
    *,
    api: GoogleWorkspaceApi,
    access_token: str,
    account_id: str,
    source: str,
    endpoint: str,
    priority: Priority = Priority.BATCH,
    timeout: float | tuple[float, float] | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Send one gated request to ``path`` on the Google Workspace ``api``, for example ``/v1/users/me/profile`` on Gmail."""
    return _google_workspace_client.request(
        method,
        api_url(_API_URLS[api], path),
        allow_redirects=False,
        source=source,
        headers={"Authorization": f"Bearer {access_token}"},
        scope=account_id,
        priority=priority,
        endpoint=endpoint,
        timeout=timeout,
        **kwargs,
    )
