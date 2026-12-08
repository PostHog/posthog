"""Mailtrap egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="mailtrap"``.

Mailtrap's rate limit page documents no rate-limit headers, so the domain has no header parser and its gauges stay
empty.
"""

from posthog.egress.observability.observability import (
    EgressObservability,
    default_normalize_endpoint,
    shared_egress_metrics,
)

mailtrap_egress = EgressObservability(shared_egress_metrics("mailtrap"), endpoint_normalizer=default_normalize_endpoint)
