"""Customer.io App API telemetry, recorded on the shared ``egress_api_*`` family under ``domain="customerio"``.

Calls record the fingerprint of the customer's App API key as their scope. Customer.io documents no rate-limit
headers, so the domain declares no header parser and its gauges stay empty.
"""

from posthog.egress.observability.observability import (
    EgressObservability,
    default_normalize_endpoint,
    shared_egress_metrics,
)

customerio_egress = EgressObservability(
    shared_egress_metrics("customerio"), endpoint_normalizer=default_normalize_endpoint
)
