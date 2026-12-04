"""ElevenLabs incarnation of the egress transport.

``elevenlabs_request`` is the one way to call ElevenLabs from anywhere in the codebase: it gates on
the instance's shared account budget and records telemetry by construction. It stays token-agnostic
like the other incarnations, so the caller owns where the API key comes from:
:mod:`posthog.egress.elevenlabs.client` reads it from settings.
"""

from collections.abc import Mapping

import requests

from posthog.egress.elevenlabs.limiter import ACCOUNT_SCOPE_ID, consume_elevenlabs_sync
from posthog.egress.elevenlabs.observability import elevenlabs_egress
from posthog.egress.limiter.policies import Priority
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient


class ElevenLabsEgressBudgetExhausted(EgressBudgetExhausted):
    """A sheddable (BATCH/NORMAL) ElevenLabs call was shed by our egress limiter before it was sent.
    Callers degrade to no audio."""


class ElevenLabsClient(EgressClient):
    """The ElevenLabs incarnation of :class:`EgressClient`. Stateless, so one shared instance serves
    every caller; wire it through :func:`elevenlabs_request`."""

    observability = elevenlabs_egress
    egress_domain = "elevenlabs"

    def _standard_headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Content-Type": "application/json"}

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return consume_elevenlabs_sync(priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> ElevenLabsEgressBudgetExhausted:
        return ElevenLabsEgressBudgetExhausted("ElevenLabs egress budget exhausted; degrading")


# Stateless, so one shared instance serves the whole process.
_elevenlabs_client = ElevenLabsClient()


def elevenlabs_request(
    method: str,
    url: str,
    *,
    api_key: str,
    source: str,
    priority: Priority = Priority.BATCH,
    endpoint: str | None = None,
    timeout: float | tuple[float, float] | None = None,
    params: Mapping[str, str] | None = None,
    json: Mapping[str, object] | None = None,
) -> requests.Response:
    """Make a gated, recorded ElevenLabs request. ``source`` attributes the call to a subsystem.

    The default lane is the most sheddable one: generated audio is an extra that every caller can do
    without, so ElevenLabs traffic must be the first to stop as the budget fills.
    """
    # The whole instance shares one ElevenLabs workspace, so every call carries the same scope.
    return _elevenlabs_client.request(
        method,
        url,
        source=source,
        headers={"xi-api-key": api_key},
        scope=ACCOUNT_SCOPE_ID,
        priority=priority,
        endpoint=endpoint,
        timeout=timeout,
        params=params,
        json=json,
    )
