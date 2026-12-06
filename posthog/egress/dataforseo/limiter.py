"""DataForSEO egress budget.

DataForSEO meters per account, and PostHog calls it with one account of its own, so the whole instance draws
from one budget under a constant scope. DataForSEO allows 10,000 calls a minute but only 30 simultaneous
requests per account, and a live call takes up to two minutes. ``ACCOUNT_IN_FLIGHT`` holds a slot for each request
while it runs, so the requests in flight stay under that cap. The rate windows cap spend: the hourly and daily
defaults bound what a runaway caller can spend before anyone notices. Raise them in settings as real traffic grows.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_dataforseo_sync``) before using a ``dataforseo:...`` limiter key.
"""

from django.conf import settings

from posthog.egress.limiter.in_flight import InFlightLimit
from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, RatePolicy, register_policy

DATAFORSEO_DOMAIN = "dataforseo"

ACCOUNT_SCOPE_ID = "default"

# The account allows 30 simultaneous requests. A rate window counts request starts, and a live call can run for two
# minutes, so the rate budget alone cannot keep the requests in flight under that cap. The lease outlasts the
# caller's longest read timeout, so a slow call keeps its slot until it ends.
ACCOUNT_IN_FLIGHT = InFlightLimit(key=f"{DATAFORSEO_DOMAIN}:account:{ACCOUNT_SCOPE_ID}", capacity=30, lease_seconds=180)


def _dataforseo_policy(_key: str) -> RatePolicy:
    """Every call is billed, so a daily window caps a day's spend on top of the per-minute and hourly ones. The
    account's cost limit in the DataForSEO dashboard is the hard stop behind it."""
    return RatePolicy(
        limits=(
            (int(getattr(settings, "DATAFORSEO_EGRESS_PER_MINUTE_BUDGET", 60)), 60.0),
            (int(getattr(settings, "DATAFORSEO_EGRESS_HOURLY_BUDGET", 2_000)), 3600.0),
            (int(getattr(settings, "DATAFORSEO_EGRESS_DAILY_BUDGET", 10_000)), 86400.0),
        ),
        in_memory_divider=4,
    )


register_policy(DATAFORSEO_DOMAIN, _dataforseo_policy)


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
