"""DataForSEO egress budget.

DataForSEO meters per account, and PostHog calls it with one account of its own, so the whole instance draws
from one budget under a constant scope. DataForSEO allows 10,000 calls a minute but only 30 simultaneous
requests per account, and a live call takes up to two minutes, so the per-minute default keeps the requests in
flight under that cap rather than near the per-minute limit. The hourly default caps what a runaway caller can
spend before anyone notices. Raise both in settings as real traffic grows.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_dataforseo_sync``) before using a ``dataforseo:...`` limiter key.
"""

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, per_minute_and_hourly_policy, register_policy

DATAFORSEO_DOMAIN = "dataforseo"

ACCOUNT_SCOPE_ID = "default"

register_policy(
    DATAFORSEO_DOMAIN,
    per_minute_and_hourly_policy(
        per_minute_setting="DATAFORSEO_EGRESS_PER_MINUTE_BUDGET",
        per_minute_default=60,
        hourly_setting="DATAFORSEO_EGRESS_HOURLY_BUDGET",
        hourly_default=2_000,
    ),
)


def dataforseo_account_key() -> str:
    """Limiter key for the instance's single DataForSEO account, the unit DataForSEO meters."""
    return f"{DATAFORSEO_DOMAIN}:account:{ACCOUNT_SCOPE_ID}"


def consume_dataforseo_sync(n: int = 1, *, priority: Priority = Priority.BATCH, source: str = "unknown") -> bool:
    """Reserve ``n`` requests against the instance's DataForSEO budget. Returns False when the budget, or this
    ``priority``'s reserved floor, is spent."""
    return get_outbound_rate_limiter().consume_sync(dataforseo_account_key(), n, priority=priority, source=source)


def pace_seconds_dataforseo(priority: Priority = Priority.BATCH) -> float:
    """Seconds to wait before the next call, for a caller that can wait, so it spreads its share of the budget
    instead of being shed. Advisory only: consume remains the sole admission authority."""
    return get_outbound_rate_limiter().pace_seconds(dataforseo_account_key(), priority=priority)
