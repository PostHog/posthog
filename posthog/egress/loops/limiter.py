"""Loops egress budget, keyed by the customer's Loops API key.

Loops meters each Loops team, and the API key is the only identity PostHog sees. Imports into several projects can
hold the same key and run at the same time, each paced on its own. The gate keys on ``scope_fingerprint(api_key)``
so those imports share one budget. A second key for the same Loops team gets its own key here, so the caller still
waits out a 429.

The default of 40 requests per minute stays under the 60 per minute Loops allows on its content endpoints, which
most import requests use. With the default reserve, ``BATCH`` imports are shed at 28 a minute, which leaves room for
the customer's own traffic on the same key.

Importing this module registers the policy as a side effect, so import it (directly or via ``consume_loops_sync``)
before using a ``loops:...`` limiter key.
"""

from django.conf import settings

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, RatePolicy, register_policy

LOOPS_DOMAIN = "loops"

_DEFAULT_PER_MINUTE_BUDGET = 40


def _loops_policy(_key: str) -> RatePolicy:
    per_minute = int(getattr(settings, "LOOPS_EGRESS_PER_MINUTE_BUDGET", _DEFAULT_PER_MINUTE_BUDGET))
    return RatePolicy(limits=((per_minute, 60.0),), in_memory_divider=4)


register_policy(LOOPS_DOMAIN, _loops_policy)


def loops_key_budget_key(scope: str) -> str:
    """Limiter key for one Loops API key. ``scope`` is the key's fingerprint, never the key."""
    return f"{LOOPS_DOMAIN}:api_key:{scope}"


def consume_loops_sync(scope: str, *, priority: Priority, source: str) -> bool:
    """Reserve one request against the key's budget. Returns False when the budget, or this ``priority``'s reserved
    floor, is spent."""
    return get_outbound_rate_limiter().consume_sync(loops_key_budget_key(scope), priority=priority, source=source)
