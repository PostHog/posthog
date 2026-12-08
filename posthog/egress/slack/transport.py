import re
import time
from enum import StrEnum
from typing import Any
from urllib.parse import unquote, urljoin, urlparse, urlsplit

import requests

from posthog.egress.slack.observability import record_slack_api_response, slack_egress
from posthog.egress.transport.transport import EgressRedirectRefused, RecordedEgressClient, api_url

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


def _is_slack_web_api_path(path: str) -> bool:
    """Whether a slack.com path could reach the Web API at ``/api``, or is too ambiguous to tell.

    A file download sends the bot token, so it must never reach a Web API method. requests removes dot
    segments before it decodes ``%2E``, and a server can read ``//``, letter case, ``%2F``, a ``;``
    suffix or a percent-escape in the first segment differently than this code. So those forms are
    refused instead of normalized. Slack file paths start with a plain segment such as ``files-pri``.

    Each segment is decoded and loses its ``;`` suffix before empty ones are dropped, the order in
    which a server that does all three would read it.
    """
    lowered = path.lower()
    if "%2f" in lowered or "%5c" in lowered:
        return True
    raw_segments = [segment for segment in lowered.split("/") if segment]
    if raw_segments and "%" in raw_segments[0]:
        return True
    names = [name for name in (unquote(segment).split(";")[0].lower() for segment in raw_segments) if name]
    if any(name in (".", "..") for name in names):
        return True
    return bool(names) and names[0] == "api"


def _prepared_slack_file_url(url: str) -> str | None:
    """The URL that requests would send for ``url``, or None when that is not a Slack file URL.

    The check reads the prepared URL, not ``url`` itself, because ``urlparse`` and requests can read
    one string as two different hosts. ``https://outside.invalid\\@files.slack.com/file`` parses as a
    Slack host but is sent to ``outside.invalid`` with the bot token, so a backslash or an ``@`` in the
    authority is refused before anything is parsed. A Slack file URL has no fragment, and urllib keeps
    everything up to the last ``#`` while urlsplit stops at the first, so any ``#`` is refused too.
    """
    if "\\" in url or "#" in url:
        return None
    _, separator, rest = url.partition("://")
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0] if separator else ""
    if "@" in authority:
        return None
    try:
        prepared_url = requests.Request("GET", url).prepare().url or ""
    except requests.RequestException:
        return None
    parsed = urlparse(prepared_url)
    if parsed.scheme != "https" or parsed.username is not None or parsed.password is not None:
        return None
    try:
        if parsed.port is not None:
            return None
    except ValueError:
        return None
    hostname = parsed.hostname or ""
    # Only a plain DNS name, because an IPv6 zone ID or a %-escape can make an address outside Slack
    # end in a Slack suffix.
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", hostname):
        return None
    if not any(hostname == suffix or hostname.endswith(f".{suffix}") for suffix in _FILE_HOST_SUFFIXES):
        return None
    is_slack_com = hostname == "slack.com" or hostname.endswith(".slack.com")
    # Both paths are checked, because requests resolves dot segments in the prepared URL, and a
    # caller that sends ``url`` as given, such as one using urllib, sends the unresolved path.
    if is_slack_com and (
        _is_slack_web_api_path(urlsplit(prepared_url).path) or _is_slack_web_api_path(urlsplit(url).path)
    ):
        return None
    return prepared_url


def is_slack_file_url(url: str) -> bool:
    return _prepared_slack_file_url(url) is not None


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

        prepared_url = _prepared_slack_file_url(next_url)
        if prepared_url is None:
            raise SlackFileRequestRefused(SlackFileRefusal.HOST, host=urlparse(next_url).hostname)
        next_url = prepared_url

        try:
            return SlackClient(app_id).request(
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
        except EgressRedirectRefused as redirect:
            # The transport refuses every redirect. This helper follows Slack's file redirects itself,
            # after the next hop passes the same host check as the first.
            if redirect.response is None:
                raise
            location = redirect.response.headers.get("Location")
            redirect.response.close()
        if not location:
            raise SlackFileRequestRefused(SlackFileRefusal.REDIRECT_WITHOUT_LOCATION)
        next_url = urljoin(next_url, location)

    raise SlackFileRequestRefused(SlackFileRefusal.TOO_MANY_REDIRECTS)
