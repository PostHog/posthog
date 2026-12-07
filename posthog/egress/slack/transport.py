from typing import Any

import requests

from posthog.egress.slack.observability import record_slack_api_response, slack_egress
from posthog.egress.transport.transport import RecordedEgressClient, api_url

_API_URL = "https://slack.com/api"


class SlackClient(RecordedEgressClient):
    """Recorded, never gated. Slack applies its limits per method, workspace and app, and returns no
    remaining-budget headers, so there is no single budget to draw from. Callers own reactive retries."""

    observability = slack_egress
    egress_domain = "slack"

    def __init__(self, app_id: str) -> None:
        self._app_id = app_id

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json"}

    def _record_response(
        self,
        response: requests.Response,
        *,
        source: str,
        scope: str | None,
        method: str,
        endpoint: str | None,
    ) -> None:
        record_slack_api_response(
            response,
            source=source,
            workspace_id=scope,
            app_id=self._app_id,
            method=method,
            endpoint=endpoint or "unknown",
        )


def slack_request(
    method: str,
    path: str,
    *,
    source: str,
    endpoint: str,
    workspace_id: str | None = None,
    app_id: str = "unknown",
    timeout: float | tuple[float, float] | None = None,
    session: requests.Session | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Send one recorded Slack Web API call to ``https://slack.com/api`` + ``path``, for example
    ``/chat.postMessage``."""
    return SlackClient(app_id).request(
        method,
        api_url(_API_URL, path),
        source=source,
        scope=workspace_id or None,
        endpoint=endpoint,
        timeout=timeout,
        session=session,
        **kwargs,
    )


def slack_file_request(
    method: str,
    url: str,
    *,
    source: str,
    endpoint: str,
    app_id: str = "unknown",
    headers: dict[str, str] | None = None,
    timeout: float | tuple[float, float] | None = None,
    allow_redirects: bool = True,
    stream: bool = False,
) -> requests.Response:
    """Send one recorded request to a Slack file URL, such as a ``url_private_download``.

    Slack returns a different file URL for each file, on file hosts that redirect, so this helper takes
    the full URL. The caller checks the host against its allowlist before each call.
    """
    return SlackClient(app_id).request(
        method,
        url,
        source=source,
        scope=None,
        endpoint=endpoint,
        headers=headers,
        timeout=timeout,
        allow_redirects=allow_redirects,
        stream=stream,
    )
