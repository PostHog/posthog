"""DataForSEO egress budget.

DataForSEO meters per account, and PostHog calls it with one account of its own, so the whole instance draws
from one budget under a constant scope. DataForSEO allows 10,000 calls a minute but only 30 simultaneous
requests per account, and a live call takes up to two minutes, so the per-minute default keeps the requests in
flight under that cap rather than near the per-minute limit. A call past the cap gets status 40209, which the caller
retries with backoff. The hourly and daily defaults cap what a runaway caller can spend before anyone notices. Raise
them in settings as real traffic grows.

Importing this module registers the policy as a side effect, so import it (directly or via
``consume_dataforseo_sync``) before using a ``dataforseo:...`` limiter key.
"""

from django.conf import settings

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import Priority, RatePolicy, register_policy

DATAFORSEO_DOMAIN = "dataforseo"

ACCOUNT_SCOPE_ID = "default"


PROJECT_SCOPE = "project"


def project_daily_budget() -> int:
    return int(getattr(settings, "DATAFORSEO_EGRESS_PROJECT_DAILY_BUDGET", 1_000))


def _dataforseo_policy(key: str) -> RatePolicy:
    """Every call is billed, so a daily window caps a day's spend on top of the per-minute and hourly ones. The
    account's cost limit in the DataForSEO dashboard is the hard stop behind it.

    A project key is a daily share of the same account, so one project cannot spend the whole account. It has one
    lane, because a project's share holds no headroom for anyone else."""
    if key.startswith(f"{DATAFORSEO_DOMAIN}:{PROJECT_SCOPE}:"):
        return RatePolicy(limits=((max(1, project_daily_budget()), 86400.0),), reserve={}, in_memory_divider=4)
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


def dataforseo_project_key(project_id: str) -> str:
    """Limiter key for one PostHog project's daily share of the account. Never a metric label: the policy keeps
    ``scope_in_metrics`` off, so projects add no series."""
    return f"{DATAFORSEO_DOMAIN}:{PROJECT_SCOPE}:{project_id}"


def consume_dataforseo_project_sync(
    project_id: str, *, priority: Priority = Priority.BATCH, source: str = "unknown"
) -> bool:
    """Reserve one request against the project's daily share. A budget of 0 or less admits nothing."""
    if project_daily_budget() <= 0:
        return False
    return get_outbound_rate_limiter().consume_sync(
        dataforseo_project_key(project_id), 1, priority=priority, source=source
    )


def consume_dataforseo_sync(n: int = 1, *, priority: Priority = Priority.BATCH, source: str = "unknown") -> bool:
    """Reserve ``n`` requests against the instance's DataForSEO budget. Returns False when the budget, or this
    ``priority``'s reserved floor, is spent."""
    return get_outbound_rate_limiter().consume_sync(dataforseo_account_key(), n, priority=priority, source=source)


def pace_seconds_dataforseo(priority: Priority = Priority.BATCH) -> float:
    """Seconds to wait before the next call, for a caller that can wait, so it spreads its share of the budget
    instead of being shed. Advisory only: consume remains the sole admission authority."""
    return get_outbound_rate_limiter().pace_seconds(dataforseo_account_key(), priority=priority)
