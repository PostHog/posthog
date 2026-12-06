"""Braze egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="braze"``.

Callers record without a scope, because the only identity is the customer's REST API key, so the domain has no header
parser and its gauges stay empty.
"""

from urllib.parse import urlparse

from posthog.egress.observability.observability import EgressObservability, shared_egress_metrics


def _normalize_braze_endpoint(url: str | None) -> str:
    # Braze passes ids as query parameters, so the path alone names the endpoint. The host names the customer's
    # Braze instance and stays out of the label.
    if not url:
        return "unknown"
    return urlparse(url).path.rstrip("/") or "/"


braze_egress = EgressObservability(shared_egress_metrics("braze"), endpoint_normalizer=_normalize_braze_endpoint)
