"""OpenAI auth server egress, declared with :class:`EgressDomain`.

OpenAI publishes no request limit for its OAuth token endpoint, so these calls are recorded but not
gated. A refresh token is single use, so a caller never retries a refresh on its own; it reports the
failure and lets the user reconnect.
"""

from typing import Any

import requests
from prometheus_client import Counter

from posthog.egress.observability.observability import EgressMetrics, default_normalize_endpoint
from posthog.egress.transport.domain import EgressDomain, EgressDomainClient

OPENAI_OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
OPENAI_OAUTH_REVOKE_URL = "https://auth.openai.com/oauth/revoke"

openai_auth = EgressDomainClient(
    EgressDomain(
        name="openai_auth",
        budget=None,
        # Every call goes out under the one Codex OAuth client id, so the identity is constant.
        fixed_scope="codex-client",
        endpoint_normalizer=default_normalize_endpoint,
        standard_headers={"Accept": "application/json"},
        # The token endpoint documents no rate-limit headers, so this domain declares no gauges.
        legacy_metrics=EgressMetrics(
            request_counter=Counter(
                "openai_auth_api_requests",
                "Outbound OpenAI auth (ChatGPT OAuth token and revoke) requests.",
                labelnames=["scope", "method", "endpoint", "status_code", "source"],
            ),
        ),
    )
)


def openai_auth_request(
    method: str,
    url: str,
    *,
    source: str,
    endpoint: str,
    timeout: float | tuple[float, float] | None = None,
    session: requests.Session | None = None,
    **kwargs: Any,
) -> requests.Response:
    return openai_auth.request(
        method,
        url,
        source=source,
        endpoint=endpoint,
        timeout=timeout,
        session=session,
        **kwargs,
    )
