"""Brevo egress telemetry, recorded on the shared ``egress_api_*`` family under ``domain="brevo"``.

The domain has no header parser. Brevo documents ``x-sib-ratelimit-remaining`` and ``x-sib-ratelimit-limit``, but each
limit belongs to one customer's account, and the only caller keys no scope on that account, so a gauge would mix every
customer's limits into one series. The caller reads the headers itself to pace.
"""

from posthog.egress.observability.observability import (
    EgressObservability,
    default_normalize_endpoint,
    shared_egress_metrics,
)

# The paths the caller uses carry only numeric ids, such as a list id.
brevo_egress = EgressObservability(shared_egress_metrics("brevo"), endpoint_normalizer=default_normalize_endpoint)
