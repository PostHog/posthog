"""Notion egress budget, keyed by the Notion connection behind one token.

Notion meters each connection, the integration principal behind one token, so every PostHog job
that holds the same token draws on the same limit. Two business knowledge sources in different
projects can store one token and sync at the same time, each paced on its own. The gate keys on
``scope_fingerprint(token)`` so those syncs share one budget. A rotated token gets a new key.

The default of 180 requests per minute is Notion's per-connection limit on every plan below
Business. PostHog cannot see the customer's plan, so the budget assumes the lowest one. Notion also
meters every connection of a workspace together, and that traffic includes tools PostHog never
sees, so the caller still honors ``Retry-After`` on a 429.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_notion_sync``) before using a ``notion:...`` limiter key.
"""

from django.conf import settings

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, RatePolicy, register_policy

NOTION_DOMAIN = "notion"

_DEFAULT_PER_MINUTE_BUDGET = 180


def _notion_policy(_key: str) -> RatePolicy:
    per_minute = int(getattr(settings, "NOTION_EGRESS_PER_MINUTE_BUDGET", _DEFAULT_PER_MINUTE_BUDGET))
    return RatePolicy(limits=((per_minute, 60.0),), in_memory_divider=4)


register_policy(NOTION_DOMAIN, _notion_policy)


def notion_connection_key(scope: str) -> str:
    """Limiter key for one Notion connection. ``scope`` is the token's fingerprint, never the token."""
    return f"{NOTION_DOMAIN}:connection:{scope}"


def consume_notion_sync(scope: str, *, priority: Priority, source: str) -> bool:
    """Reserve one request against the connection's budget. Returns False when the budget, or this
    ``priority``'s reserved floor, is spent."""
    return get_outbound_rate_limiter().consume_sync(notion_connection_key(scope), priority=priority, source=source)
