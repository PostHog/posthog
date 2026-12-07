"""Mailtrap egress budgets, keyed by the Mailtrap account a token reads.

Mailtrap meters the contacts and suppressions APIs per account, and every other endpoint per token. Imports in
different projects can read the same account at the same time, so each call draws on a budget keyed by that account.
Each API that Mailtrap meters on its own gets its own policy, so a contacts read never spends the suppressions budget.
The budgets sit at Mailtrap's documented limits, and the default reserve keeps a BATCH caller to 70% of each.

Importing this module registers the policies as a side effect, so import it (directly or via ``consume_mailtrap_sync``)
before using a ``mailtrap*:...`` limiter key.
"""

from urllib.parse import urlparse

from django.conf import settings

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import PolicyProvider, Priority, RatePolicy, register_policy

MAILTRAP_DOMAIN = "mailtrap"
MAILTRAP_CONTACTS_DOMAIN = "mailtrap_contacts"
MAILTRAP_SUPPRESSIONS_DOMAIN = "mailtrap_suppressions"


def _policy(setting: str, default: int, period_seconds: float) -> PolicyProvider:
    def provider(_key: str) -> RatePolicy:
        return RatePolicy(limits=((int(getattr(settings, setting, default)), period_seconds),), in_memory_divider=4)

    return provider


# Mailtrap meters this one per token. Keying it on the account is stricter when an account has several tokens.
register_policy(MAILTRAP_DOMAIN, _policy("MAILTRAP_EGRESS_PER_10_SECONDS_BUDGET", 150, 10.0))
register_policy(MAILTRAP_CONTACTS_DOMAIN, _policy("MAILTRAP_EGRESS_CONTACTS_PER_MINUTE_BUDGET", 200, 60.0))
register_policy(MAILTRAP_SUPPRESSIONS_DOMAIN, _policy("MAILTRAP_EGRESS_SUPPRESSIONS_PER_MINUTE_BUDGET", 10, 60.0))


def _limiter_domain(path_or_url: str) -> str:
    path = urlparse(path_or_url).path.rstrip("/")
    if path == "/api/suppressions" or path.startswith("/api/suppressions/"):
        return MAILTRAP_SUPPRESSIONS_DOMAIN
    if path == "/api/contacts" or path.startswith("/api/contacts/"):
        return MAILTRAP_CONTACTS_DOMAIN
    return MAILTRAP_DOMAIN


def mailtrap_account_key(scope: str, url: str) -> str:
    """Limiter key for the budget ``url`` draws on. ``scope`` is the account id, or a token's fingerprint when the
    token reads more than one account."""
    return f"{_limiter_domain(url)}:account:{scope}"


def consume_mailtrap_sync(scope: str, url: str, *, priority: Priority, source: str) -> bool:
    """Reserve one request against the account's budget for ``url``. Returns False when the budget, or this
    ``priority``'s reserved floor, is spent."""
    return get_outbound_rate_limiter().consume_sync(mailtrap_account_key(scope, url), priority=priority, source=source)


def pace_seconds_mailtrap(scope: str, url: str, *, priority: Priority) -> float:
    """Seconds to wait before the next call, read from the shared window. Advisory: consume still decides."""
    return get_outbound_rate_limiter().pace_seconds(mailtrap_account_key(scope, url), priority=priority)


def admission_interval_mailtrap(scope: str, url: str, *, priority: Priority) -> float:
    """Seconds between admissions that keep a steady caller inside its lane's share of the budget for ``url``."""
    return get_outbound_rate_limiter().admission_interval_seconds(mailtrap_account_key(scope, url), priority=priority)
