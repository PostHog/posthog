import time
from enum import StrEnum
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from posthog.egress.slack.observability import record_slack_api_response, slack_egress
from posthog.egress.transport.transport import RecordedEgressClient, api_url

_API_URL = "https://slack.com/api"

_FILE_HOST_SUFFIXES = ("slack.com", "slack-edge.com", "slack-files.com")
_MAX_FILE_REDIRECTS = 5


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
        allow_redirects=False,
        source=source,
        scope=workspace_id or None,
        endpoint=endpoint,
        timeout=timeout,
        session=session,
        **kwargs,
    )


def is_slack_file_url(url: str) -> bool:
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    if parsed.scheme != "https":
        return False
    return any(hostname == suffix or hostname.endswith(f".{suffix}") for suffix in _FILE_HOST_SUFFIXES)


class SlackFileRefusal(StrEnum):
    HOST = "host"
    DEADLINE = "deadline"
    REDIRECT_WITHOUT_LOCATION = "redirect_without_location"
    TOO_MANY_REDIRECTS = "too_many_redirects"


class SlackFileRequestRefused(Exception):
    """``slack_file_request`` stopped before it had a final response. ``host`` is set for ``HOST``."""

    def __init__(self, reason: SlackFileRefusal, *, host: str | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.host = host


def slack_file_request(
    url: str,
    *,
    source: str,
    endpoint: str,
    timeout: float,
    app_id: str = "unknown",
    headers: dict[str, str] | None = None,
    deadline: float | None = None,
    stream: bool = False,
) -> requests.Response:
    """GET a Slack file URL, such as a ``url_private_download``, and record each hop.

    Slack returns a different file URL for each file, on file hosts that redirect, so this helper takes
    the full URL and follows redirects itself. Every hop must be https on a Slack file host, because
    the bot token goes with it. ``deadline`` is a ``time.monotonic()`` value that stops the walk.
    Raises ``SlackFileRequestRefused`` when a hop is refused or the walk stops. The caller closes the
    returned response.
    """
    next_url = url
    for _ in range(_MAX_FILE_REDIRECTS + 1):
        hop_timeout = timeout
        if deadline is not None:
            seconds_left = deadline - time.monotonic()
            if seconds_left <= 0:
                raise SlackFileRequestRefused(SlackFileRefusal.DEADLINE)
            # `requests` applies a scalar timeout to the connect and to each socket read,
            # not to the whole response, so a slow-drip body can hold a streamed download
            # far past it. Clamping to what is left before the deadline keeps one such
            # download from consuming time the caller's remaining work needs.
            hop_timeout = min(timeout, seconds_left)

        if not is_slack_file_url(next_url):
            raise SlackFileRequestRefused(SlackFileRefusal.HOST, host=urlparse(next_url).hostname)

        response = SlackClient(app_id).request(
            "GET",
            next_url,
            source=source,
            scope=None,
            endpoint=endpoint,
            headers=headers,
            timeout=hop_timeout,
            allow_redirects=False,
            stream=stream,
        )
        if not response.is_redirect:
            return response

        location = response.headers.get("Location")
        response.close()
        if not location:
            raise SlackFileRequestRefused(SlackFileRefusal.REDIRECT_WITHOUT_LOCATION)
        next_url = urljoin(next_url, location)

    raise SlackFileRequestRefused(SlackFileRefusal.TOO_MANY_REDIRECTS)
