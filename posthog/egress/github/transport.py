"""GitHub incarnation of the egress transport.

``github_request`` is the one way to call GitHub from anywhere in the codebase: it gates on the shared
per-installation budget and records telemetry by construction, so a caller physically can't forget
either. It is *token-agnostic* — pass whatever ``Authorization`` header the caller holds (installation
token, user token, PAT, or PostHog's shared token) and the ``installation_id`` as ``scope`` when known.
Callers pass an API path, never a URL: the GitHub hosts are named only in this module.

This module lives in ``egress`` (not the model layer) and imports nothing from ``posthog.models`` — the
model-coupled ``GitHubIntegrationBase`` is a *consumer* of this, not the other way round. ``GITHUB_API_VERSION``
is defined here for the same reason: the transport needs it, and it can't reach back into ``integration.py``.
"""

import time
from collections.abc import Mapping
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from posthog.egress.github.limiter import classify_github_resource, consume_github_installation_sync
from posthog.egress.github.observability import github_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import AsyncEgressClient, EgressBudgetExhausted, EgressClient, api_url

if TYPE_CHECKING:
    import aiohttp

# The GitHub REST API version we pin every request to. Lives here (not integration.py) so the egress
# layer stays free of any posthog.models import; integration.py imports it back from here.
GITHUB_API_VERSION = "2022-11-28"

_API_HOST = "api.github.com"
_API_URL = "https://api.github.com"
_RAW_URL = "https://raw.githubusercontent.com"


class GitHubEgressBudgetExhausted(EgressBudgetExhausted):
    """A deferrable (BATCH/NORMAL) GitHub call was shed by our egress limiter before it was sent —
    the proactive, our-side twin of :class:`GitHubRateLimitError`. This is our own budget, so a caller
    that can defer (e.g. the warehouse sync) catches it and backs off."""


class GitHubRateLimitError(Exception):
    """GitHub itself rate-limited an outbound call (a 429, or a 403 with a rate-limit body) — the
    reactive, GitHub-side twin of :class:`GitHubEgressBudgetExhausted`. A GitHub egress condition, so it
    lives here (not the model layer); it deliberately does not subclass ``GitHubIntegrationError`` — a
    transient rate limit isn't a fatal integration failure. ``retry_after`` (seconds) is the backoff
    hint; :func:`raise_if_github_rate_limited` always sets it, hand-built instances may not."""

    def __init__(self, message: str, reset_at: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.reset_at = reset_at
        self.retry_after = retry_after


def raise_if_github_rate_limited(response: requests.Response) -> None:
    """Raise :class:`GitHubRateLimitError` when the response signals a GitHub rate limit. Safe to call
    unconditionally after any GitHub API response. Covers every documented signal: secondary 429,
    primary 403 with an exhausted window (``X-RateLimit-Remaining: 0``) or a ``Retry-After`` hint,
    and 403s that only mark the limit in the body (rate limit / abuse detection)."""
    if response.status_code == 429:
        is_rate_limited = True
    elif response.status_code == 403:
        if response.headers.get("retry-after") or response.headers.get("x-ratelimit-remaining") == "0":
            is_rate_limited = True
        else:
            try:
                body = response.text
            except Exception:
                body = ""
            body = body.lower()
            is_rate_limited = "rate limit" in body or "abuse detection" in body
    else:
        return

    if not is_rate_limited:
        return

    def _int_header(name: str) -> int | None:
        val = response.headers.get(name)
        if not val:
            return None
        try:
            return int(val)
        except (ValueError, TypeError):
            return None

    reset_at = _int_header("x-ratelimit-reset")
    retry_after = _int_header("retry-after")
    if retry_after is None and reset_at is not None:
        retry_after = max(1, reset_at - int(time.time()))
    if retry_after is None:
        # No timing headers at all (body-only signal) — GitHub's documented guidance is to wait ≥1 minute.
        retry_after = 60

    raise GitHubRateLimitError(
        f"GitHub API rate limit exceeded (resets at {reset_at})",
        reset_at=reset_at,
        retry_after=retry_after,
    )


class GitHubClient(EgressClient):
    """The GitHub incarnation of :class:`EgressClient`. Stateless and token-agnostic, so one shared
    instance serves every caller; wire it through :func:`github_request`."""

    observability = github_egress
    egress_domain = "github"
    span_name = "github.http.request"
    # PAT and public-token callers have no installation, so they record volume without drawing on a
    # budget. See "Identity-blind callers and the PAT scope decision" in github/README.md.
    unscoped_calls_skip_gate = True

    def _span_attributes(
        self,
        method: str,
        url: str,
        *,
        source: str,
        scope: str | None,
        priority: Priority,
        endpoint: str | None,
    ) -> dict[str, str | bool]:
        return {
            **super()._span_attributes(method, url, source=source, scope=scope, priority=priority, endpoint=endpoint),
            "github.resource": classify_github_resource(url).value,
        }

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": GITHUB_API_VERSION}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_github_installation_sync(
            scope, resource=classify_github_resource(url), priority=priority, source=source
        )

    def _budget_exhausted_error(self, scope: str) -> GitHubEgressBudgetExhausted:
        return GitHubEgressBudgetExhausted(
            f"GitHub egress budget exhausted for installation {scope}; deferring", scope=scope
        )


# Stateless — one shared instance for the whole process.
_github_client = GitHubClient()


def _pooled_session(base_url: str, pool_size: int) -> requests.Session:
    session = requests.Session()
    session.mount(base_url, HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size))
    return session


def github_api_session(pool_size: int) -> requests.Session:
    """A session for :func:`github_request` that keeps ``pool_size`` connections to the API host.

    requests pools ten connections by default and discards the overflow, so a caller that runs more
    threads than that passes its worker count here, or most of a batch pays a fresh TLS handshake.
    """
    return _pooled_session(_API_URL, pool_size)


def github_raw_session(pool_size: int) -> requests.Session:
    """Like :func:`github_api_session`, for :func:`github_raw_request`."""
    return _pooled_session(_RAW_URL, pool_size)


def github_api_path(url: str) -> str:
    """Turn an absolute GitHub API URL into the path and query that :func:`github_request` takes.

    For URLs GitHub hands back, such as a ``Link: <...>; rel="next"`` page or a ``url`` field in a
    payload. Raises ``ValueError`` for any other scheme or host, so a forged or unexpected URL never
    receives the caller's token."""
    # The error does not repeat the URL, because a URL from a response can carry a token in its query.
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != _API_HOST:
        raise ValueError("Not a GitHub API URL: it must be https on the GitHub API host, with no userinfo or port")
    if not parsed.path.startswith("/"):
        raise ValueError("GitHub API URL has no path")
    if parsed.query:
        return f"{parsed.path}?{parsed.query}"
    return parsed.path


def github_request(
    method: str,
    path: str,
    *,
    source: str,
    headers: dict[str, str] | None = None,
    installation_id: str | None = None,
    priority: Priority,
    endpoint: str | None = None,
    timeout: float | tuple[float, float] | None = None,
    session: requests.Session | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Make a gated, recorded request to the GitHub API at ``path``, for example ``/repos/o/r/pulls``.

    ``path`` may carry a query string. ``api_url`` refuses one that could change the host, so the
    GitHub API host stays in this module; :func:`github_api_path` converts a ``next`` link.
    ``installation_id`` is the shared budget owner — pass it when known so the call is gated (at
    ``priority``) and the rate-limit gauges are set; leave it ``None`` for identity-blind callers
    (raw PATs, PostHog's public token), which record volume only. ``source`` attributes the call to
    a subsystem. ``headers`` must carry the caller's ``Authorization``."""
    # Unlike the other domains, redirects are followed: job logs and tarballs redirect to download
    # hosts, and requests drops Authorization on a redirect to another host.
    return _github_client.request(
        method,
        api_url(_API_URL, path),
        source=source,
        headers=headers,
        scope=installation_id,
        priority=priority,
        endpoint=endpoint,
        timeout=timeout,
        session=session,
        **kwargs,
    )


def github_raw_request(
    method: str,
    path: str,
    *,
    source: str,
    headers: dict[str, str] | None = None,
    installation_id: str | None = None,
    priority: Priority,
    endpoint: str | None = None,
    timeout: float | tuple[float, float] | None = None,
    session: requests.Session | None = None,
    stream: bool = False,
) -> requests.Response:
    """Like :func:`github_request`, for a file on the raw content host at ``path``, for example
    ``/owner/repo/main/README.md``. Gated and recorded the same way: raw downloads authenticated with an
    installation token draw on that installation's ``core`` budget."""
    return _github_client.request(
        method,
        api_url(_RAW_URL, path),
        source=source,
        headers=headers,
        scope=installation_id,
        priority=priority,
        endpoint=endpoint,
        timeout=timeout,
        session=session,
        stream=stream,
    )


class AsyncGitHubClient(AsyncEgressClient):
    observability = _github_client.observability
    egress_domain = "github"
    span_name = _github_client.span_name
    unscoped_calls_skip_gate = _github_client.unscoped_calls_skip_gate

    def _span_attributes(
        self,
        method: str,
        url: str,
        *,
        source: str,
        scope: str | None,
        priority: Priority,
        endpoint: str | None,
    ) -> dict[str, str | bool]:
        return _github_client._span_attributes(
            method, url, source=source, scope=scope, priority=priority, endpoint=endpoint
        )

    def _standard_headers(self) -> dict[str, str]:
        return _github_client._standard_headers()

    async def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        from posthog.egress.transport.async_client import run_sync_egress

        return await run_sync_egress(partial(_github_client._consume, scope, priority, source, url)) is True

    def _budget_exhausted_error(self, scope: str) -> GitHubEgressBudgetExhausted:
        return _github_client._budget_exhausted_error(scope)


_async_github_client = AsyncGitHubClient()


async def async_github_request(
    session: "aiohttp.ClientSession",
    method: str,
    path: str,
    *,
    source: str,
    headers: dict[str, str] | None = None,
    installation_id: str | None = None,
    priority: Priority,
    endpoint: str | None = None,
    params: Mapping[str, str | int] | None = None,
    allow_redirects: bool = False,
) -> "aiohttp.ClientResponse":
    url = api_url(_API_URL, path)
    return await _async_github_client.request(
        session,
        method,
        url,
        source=source,
        headers=headers,
        scope=installation_id,
        priority=priority,
        endpoint=endpoint or github_egress.normalize_endpoint(url),
        params=params,
        allow_redirects=allow_redirects,
    )
