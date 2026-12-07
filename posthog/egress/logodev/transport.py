"""logo.dev incarnation of the egress transport.

``logodev_request`` is the one way to call logo.dev from anywhere in the codebase: it gates on the
instance's shared account budget and records telemetry by construction. The caller owns the
endpoint-specific auth: image requests use a publishable key query parameter, while Search API
requests use a secret key bearer token.
"""

from enum import StrEnum
from typing import Any

import requests

from posthog.egress.limiter.policies import Priority
from posthog.egress.logodev.limiter import ACCOUNT_SCOPE_ID, consume_logodev_sync
from posthog.egress.logodev.observability import logodev_egress
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient, api_url

_API_URL = "https://api.logo.dev"
_IMG_URL = "https://img.logo.dev"


class LogoDevHost(StrEnum):
    """The logo.dev host a call goes to: the Search API or the image service."""

    API = "api"
    IMG = "img"


_HOST_URLS = {LogoDevHost.API: _API_URL, LogoDevHost.IMG: _IMG_URL}


class LogoDevEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable (BATCH/NORMAL) logo.dev call was shed by our egress limiter before it was sent.
    Callers that can degrade (e.g. an icon search returning no results) catch this and do so."""


class LogoDevClient(EgressClient):
    """The logo.dev incarnation of :class:`EgressClient`. Stateless — one shared instance serves
    every caller; wire it through :func:`logodev_request`."""

    observability = logodev_egress
    egress_domain = "logodev"

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_logodev_sync(priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> LogoDevEgressBudgetExhausted:
        return LogoDevEgressBudgetExhausted("logo.dev egress budget exhausted; degrading")


# Stateless — one shared instance for the whole process.
_logodev_client = LogoDevClient()


def logodev_request(
    method: str,
    path: str,
    *,
    host: LogoDevHost,
    source: str,
    priority: Priority = Priority.NORMAL,
    endpoint: str | None = None,
    timeout: float | tuple[float, float] | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Make a gated, recorded request to ``path`` on the logo.dev ``host``. ``source`` attributes the call to a subsystem;
    callers pass the authentication required by their selected logo.dev endpoint."""
    # The whole instance shares one logo.dev account, so every call carries the same scope.
    return _logodev_client.request(
        method,
        api_url(_HOST_URLS[host], path),
        # The Search API call carries the secret key, so it never follows a redirect. An image call carries
        # only the publishable key in its own query string, which a redirect to another host does not
        # repeat, so it keeps following redirects in case the image service sends one.
        allow_redirects=host is LogoDevHost.IMG,
        source=source,
        scope=ACCOUNT_SCOPE_ID,
        priority=priority,
        endpoint=endpoint,
        timeout=timeout,
        **kwargs,
    )
