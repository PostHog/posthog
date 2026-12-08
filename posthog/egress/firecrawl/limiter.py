"""Firecrawl egress budget.

Firecrawl meters per account and bills credits per call, and a PostHog instance holds a single
Firecrawl API key, so the whole instance draws from one shared budget under a constant scope.
Firecrawl's per-plan request limits are not discoverable from the running process, so the defaults
below are operator ceilings on spend rather than observed provider limits: they exist to stop a
retry loop or a burst of sign-ups from spending a plan's credits, not to mirror Firecrawl's own
limit. Raise them in settings when real traffic outgrows them.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_firecrawl_sync``) before using a ``firecrawl:...`` limiter key.
"""

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, per_minute_and_hourly_policy, register_policy

FIRECRAWL_DOMAIN = "firecrawl"

# One Firecrawl account per instance, so a constant id carries the instance-wide shared budget.
ACCOUNT_SCOPE_ID = "default"

# Operator ceilings on credit spend, not observed provider limits. Each scrape costs a credit, so
# the per-minute rate smooths a burst of concurrent sign-ups and the hourly rate caps what a runaway
# caller can spend before someone notices. Nothing in this domain runs CRITICAL, because the scraped
# URL is derived from user-supplied input and a never-shed lane would make the budget advisory.
register_policy(
    FIRECRAWL_DOMAIN,
    per_minute_and_hourly_policy(
        per_minute_setting="FIRECRAWL_EGRESS_PER_MINUTE_BUDGET",
        per_minute_default=60,
        hourly_setting="FIRECRAWL_EGRESS_HOURLY_BUDGET",
        hourly_default=1_000,
    ),
)


def firecrawl_account_key() -> str:
    """Limiter key for the instance's single Firecrawl account, which is the unit Firecrawl meters."""
    return f"{FIRECRAWL_DOMAIN}:account:{ACCOUNT_SCOPE_ID}"


def consume_firecrawl_sync(n: int = 1, *, priority: Priority = Priority.NORMAL, source: str = "unknown") -> bool:
    """Reserve ``n`` requests against the instance's Firecrawl budget. Returns False when the budget
    (or this ``priority``'s reserved floor) is exhausted, so degrade gracefully rather than calling out."""
    return get_outbound_rate_limiter().consume_sync(firecrawl_account_key(), n, priority=priority, source=source)


def pace_seconds_firecrawl(priority: Priority = Priority.NORMAL) -> float:
    """Seconds to wait before the next call, for a caller that can wait (a bulk run) so it spreads
    its share of the budget instead of bursting into it and being shed. Advisory only: consume
    remains the sole admission authority."""
    return get_outbound_rate_limiter().pace_seconds(firecrawl_account_key(), priority=priority)


def admission_interval_firecrawl(priority: Priority = Priority.NORMAL) -> float:
    """Seconds between admissions that keep a steady caller inside this priority's share of the
    budget, from the policy alone. See OutboundRateLimiter.admission_interval_seconds."""
    return get_outbound_rate_limiter().admission_interval_seconds(firecrawl_account_key(), priority=priority)
