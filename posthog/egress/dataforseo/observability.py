"""DataForSEO egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="dataforseo"``.

DataForSEO documents no rate-limit response headers: it reports throttling in the body's status codes, so the
domain has no header parser and its gauges stay empty. Its paths carry no ids, so the default normalizer keeps
them as they are.
"""

from posthog.egress.observability.observability import (
    EgressObservability,
    default_normalize_endpoint,
    shared_egress_metrics,
)

dataforseo_egress = EgressObservability(
    shared_egress_metrics("dataforseo"), endpoint_normalizer=default_normalize_endpoint
)
