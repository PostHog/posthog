"""Customer.io App API egress budget, keyed by the customer's App API key.

Customer.io limits most App API endpoints to 10 requests a second, and the key is the only identity PostHog sees.
Imports into several projects can hold the same key and run at the same time, so the gate keys on
``scope_fingerprint(api_key)`` and those imports share one budget.

The defaults of 5 requests a second and 300 a minute are half the documented limit, which leaves room for the
customer's own App API traffic on the same workspace. The second window keeps imports running at the same time from
bursting past Customer.io's per-second limit together. With the default reserve, ``BATCH`` imports are shed at 3 a
second and 210 a minute.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_customerio_sync``) before using a ``customerio:...`` limiter key.
"""

from django.conf import settings

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, RatePolicy, register_policy

CUSTOMERIO_DOMAIN = "customerio"

_DEFAULT_PER_SECOND_BUDGET = 5
_DEFAULT_PER_MINUTE_BUDGET = 300


def _customerio_policy(_key: str) -> RatePolicy:
    per_second = int(getattr(settings, "CUSTOMERIO_EGRESS_PER_SECOND_BUDGET", _DEFAULT_PER_SECOND_BUDGET))
    per_minute = int(getattr(settings, "CUSTOMERIO_EGRESS_PER_MINUTE_BUDGET", _DEFAULT_PER_MINUTE_BUDGET))
    return RatePolicy(limits=((per_second, 1.0), (per_minute, 60.0)), in_memory_divider=4)


register_policy(CUSTOMERIO_DOMAIN, _customerio_policy)


def customerio_key_budget_key(scope: str) -> str:
    """Limiter key for one App API key. ``scope`` is the key's fingerprint, never the key."""
    return f"{CUSTOMERIO_DOMAIN}:api_key:{scope}"


def consume_customerio_sync(scope: str, *, priority: Priority, source: str) -> bool:
    """Reserve one request against the key's budget. Returns False when the budget, or this ``priority``'s reserved
    floor, is spent."""
    return get_outbound_rate_limiter().consume_sync(customerio_key_budget_key(scope), priority=priority, source=source)


def customerio_wait_seconds(scope: str, *, priority: Priority) -> float:
    """Seconds a caller walking pages waits before its next call, so the gate admits the call rather than sheds it.
    The longer of the shared window's pace and the steady interval of this lane's share."""
    limiter = get_outbound_rate_limiter()
    key = customerio_key_budget_key(scope)
    return max(limiter.pace_seconds(key, priority=priority), limiter.admission_interval_seconds(key, priority=priority))
