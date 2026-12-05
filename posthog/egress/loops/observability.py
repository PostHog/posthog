"""Loops egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="loops"``.

Callers record without a scope, because the only identity is the customer's API key, so the domain has no header
parser and its gauges stay empty.
"""

from urllib.parse import urlparse

from posthog.egress.observability.observability import EgressObservability, shared_egress_metrics

# Collections whose next path segment is a Loops id, such as /v1/email-messages/<id>.
_ID_COLLECTIONS = frozenset({"email-messages"})


def _normalize_loops_endpoint(url: str | None) -> str:
    if not url:
        return "unknown"
    path = urlparse(url).path.strip("/")
    if not path:
        return "/"
    segments = path.split("/")
    return "/" + "/".join(
        "{id}" if previous in _ID_COLLECTIONS else segment for previous, segment in zip(["", *segments[:-1]], segments)
    )


loops_egress = EgressObservability(shared_egress_metrics("loops"), endpoint_normalizer=_normalize_loops_endpoint)
