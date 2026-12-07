"""Mailtrap egress budgets, keyed by the Mailtrap account a token reads.

Mailtrap meters the contacts and suppressions APIs per account, and every request per token. Imports in different
projects can read the same account at the same time, so each call draws on a budget keyed by that account. Each API
that Mailtrap meters on its own gets its own policy, so a contacts read never spends the suppressions budget, and every
call also draws on the general budget.
The budgets sit at Mailtrap's documented limits, and the default reserve keeps a BATCH caller to 70% of each.

Importing this module registers the policies as a side effect, so import it (directly or via ``consume_mailtrap_sync``)
before using a ``mailtrap*:...`` limiter key.
"""

import re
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


# Letters, digits, `-` and `_` only, so no dot segment, encoded character or query can send the token to another
# endpoint than the one the budget was charged for.
_API_PATH = re.compile(r"/api(?:/[A-Za-z0-9_-]+)+")


def mailtrap_api_path(path: str) -> str:
    """``path`` when it names an endpoint of the account API, such as ``/api/contacts``. Raises ValueError otherwise."""
    if not _API_PATH.fullmatch(path):
        raise ValueError(f"Mailtrap API path must be /api/ followed by plain segments, got {path!r}")
    return path


def _limiter_domain(path_or_url: str) -> str:
    path = mailtrap_api_path(urlparse(path_or_url).path)
    if path == "/api/suppressions" or path.startswith("/api/suppressions/"):
        return MAILTRAP_SUPPRESSIONS_DOMAIN
    if path == "/api/contacts" or path.startswith("/api/contacts/"):
        return MAILTRAP_CONTACTS_DOMAIN
    return MAILTRAP_DOMAIN


def mailtrap_account_key(scope: str, url: str) -> str:
    """Limiter key for the endpoint budget ``url`` draws on. ``scope`` is the account id, or a token's fingerprint
    while the token's account isn't known yet."""
    return f"{_limiter_domain(url)}:account:{scope}"


def _keys(scope: str, url: str) -> list[str]:
    # The endpoint's own budget first: it is the smaller one, so a shed call spends nothing from the general budget.
    return list(dict.fromkeys((mailtrap_account_key(scope, url), f"{MAILTRAP_DOMAIN}:account:{scope}")))


def consume_mailtrap_sync(scope: str, url: str, *, priority: Priority, source: str) -> bool:
    """Reserve one request against the account's budget for ``url`` and its general budget. Returns False when a
    budget, or this ``priority``'s reserved floor, is spent."""
    limiter = get_outbound_rate_limiter()
    return all(limiter.consume_sync(key, priority=priority, source=source) for key in _keys(scope, url))


def pace_seconds_mailtrap(scope: str, url: str, *, priority: Priority) -> float:
    """Seconds to wait before the next call, read from the shared windows. Advisory: consume still decides."""
    limiter = get_outbound_rate_limiter()
    return max(limiter.pace_seconds(key, priority=priority) for key in _keys(scope, url))


def admission_interval_mailtrap(scope: str, url: str, *, priority: Priority) -> float:
    """Seconds between admissions that keep a steady caller inside its lane's share of every budget ``url`` draws
    on."""
    limiter = get_outbound_rate_limiter()
    return max(limiter.admission_interval_seconds(key, priority=priority) for key in _keys(scope, url))
