"""GitHub egress — the first consumer of the outbound rate limiter.

A GitHub App installation gets 5,000–15,000 REST requests/hour on the ``core`` resource
depending on the account's plan tier, shared across every PostHog consumer of that
installation (warehouse sources, Tasks, Code, Conversations, Visual review). GitHub meters
its other REST resources on their own separate, per-installation counters — ``search`` at a
fixed 30/min and ``code_search`` at a fixed 10/min, regardless of plan. So each resource
gets its own limiter domain and budget here rather than sharing one envelope: charging a
``/search/code`` call (10/min real ceiling) against the 5,000/hour core budget let it sail
through while GitHub itself 403/429'd it.

This module budgets ``core`` to each installation's observed tier and the two search
resources to their fixed real ceilings, registering each as a policy keyed per installation.

Importing this module registers the policies as a side effect — import it (directly or via
``acquire_github_installation``) before using a ``github*:...`` limiter key.
"""

import time
from enum import Enum
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache, caches

from django_redis.cache import RedisCache
from redis.backoff import NoBackoff
from redis.retry import Retry

if TYPE_CHECKING:
    import requests

from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import (
    DEFAULT_RESERVE,
    Priority,
    RatePolicy,
    per_minute_and_hourly_policy,
    register_policy,
    resolve_policy,
)
from posthog.redis import get_client

GITHUB_DOMAIN = "github"
GITHUB_SEARCH_DOMAIN = "github_search"
GITHUB_CODE_SEARCH_DOMAIN = "github_code_search"

# Budget scope for PostHog's own shared token (``settings.GITHUB_TOKEN``), which has no installation.
# GitHub meters a token's search resources per account at the same fixed rates as an installation's,
# so the static search budgets below fit it unchanged. Its core limit is 5,000/hour, below the
# installation default, so a core caller adopting this scope must account for that.
POSTHOG_SHARED_TOKEN_SCOPE_ID = "posthog_shared_token"


class GitHubRateResource(Enum):
    """A GitHub REST rate-limit resource — each metered on its own per-installation counter."""

    CORE = "core"
    SEARCH = "search"
    CODE_SEARCH = "code_search"


def classify_github_resource(url: str) -> GitHubRateResource:
    """Map a GitHub API URL to the resource GitHub meters it against.

    ``/search/code`` is the ``code_search`` resource (10/min); any other ``/search/...`` is
    ``search`` (30/min); everything else is ``core``. GraphQL (``/graphql``) deliberately routes
    to ``core``: GitHub meters it on its own tier-scaled *point*-based resource, and a plain
    request counter can't model point costs — charging it to our core envelope errs conservative.
    """
    parsed = urlparse(url)
    # Only the API host meters search; a raw file at /search/code/... is an ordinary core read.
    if parsed.hostname is not None and parsed.hostname != "api.github.com":
        return GitHubRateResource.CORE
    path = parsed.path
    if path == "/search/code" or path.startswith("/search/code/"):
        return GitHubRateResource.CODE_SEARCH
    if path == "/search" or path.startswith("/search/"):
        return GitHubRateResource.SEARCH
    return GitHubRateResource.CORE


# Maps a resource to the limiter domain that carries its budget. New domains (not key suffixes)
# so resolve_policy dispatches on them, installation_id_from_key's rpartition still round-trips,
# and outbound_rate_limit_decisions_total gets a distinct metric series per resource for free.
_RESOURCE_DOMAINS: dict[GitHubRateResource, str] = {
    GitHubRateResource.CORE: GITHUB_DOMAIN,
    GitHubRateResource.SEARCH: GITHUB_SEARCH_DOMAIN,
    GitHubRateResource.CODE_SEARCH: GITHUB_CODE_SEARCH_DOMAIN,
}

# Applied instead of DEFAULT_RESERVE when an installation has served no recent interactive traffic.
# The default BATCH floor keeps headroom for user-facing calls; on an installation whose only consumer is a bulk one
# — a warehouse backfill of a repository nothing else touches — it holds that headroom against
# contention which never arrives, and forfeits a third of the budget for the whole run. The hourly
# budget is what decides whether a large backfill finishes, so that third is the difference between
# one run and several.
#
# BATCH keeps a floor rather than the entire budget, and that floor is never smaller than NORMAL's
# own (0.10): a zero floor denies the first interactive call before its own marker can apply, and
# anything smaller than NORMAL's floor lets an unopposed backfill saturate the window past the
# point where that first interactive call would be admitted at all, regardless of the marker it
# just wrote. NORMAL's floor itself stays unchanged, because CRITICAL traffic arrives with no
# warning.
_IDLE_RESERVE: dict[Priority, float] = {**DEFAULT_RESERVE, Priority.BATCH: DEFAULT_RESERVE[Priority.NORMAL]}

# How long one interactive call holds the full reserve in place. Longer than a quiet gap in genuine
# interactive use, so the budget does not flap part-way through a backfill, and far shorter than a
# backfill, so a single configuration action does not reserve headroom for hours.
INTERACTIVE_DEMAND_TTL_SECONDS = 15 * 60

# Default under GitHub's real 15k/hr ceiling so the reactive backoff (GitHubRateLimitError in
# posthog/egress/github/transport.py) absorbs drift between our local count and GitHub's actual
# counter — clock skew, multi-process races, and untracked PAT traffic on the same account.
# When the installation's real limit has been observed from response headers, the budget scales
# down to that tier instead (see _tier_budgets) — most installations sit on GitHub's 5k tier,
# where this default would never fire.
_DEFAULT_HOURLY_BUDGET = 13_500

# A per-minute smoothing cap layered on top of the hourly budget, so no single consumer can drain
# the shared hourly budget in seconds and we stay clear of GitHub's documented ~900 requests/min
# secondary limit (750 keeps a comfortable margin under it). Both settings are operator ceilings:
# tier scaling can only lower them, never exceed them.
_DEFAULT_PER_MINUTE_BUDGET = 750

# The installation's core-resource X-RateLimit-Limit, as last observed from a successful
# installation-token response (written by GitHubIntegrationBase.api_request via
# remember_observed_core_limit). Long TTL: the tier changes only when the customer's GitHub plan
# does, and any traffic refreshes it.
OBSERVED_CORE_LIMIT_TTL_SECONDS = 7 * 24 * 3600

# Below GitHub's smallest real app tier (5,000). Rejects junk observations — an unauthenticated
# 60-limit, a bool, a tiny garbage value — that would otherwise clamp or crash the budget math.
_SANE_MIN_OBSERVED_LIMIT = 1_000

# Process-local memos so the hot paths stay off Redis: the gate would otherwise pay one extra
# (event-loop-blocking, on async callers) GET per acquire, and the recorder one SET per response,
# for a value that changes only when a customer's GitHub plan does.
_OBSERVED_MEMO_TTL_SECONDS = 60.0
_observed_memo: dict[str, tuple[int | None, float]] = {}
# Rewrite the shared cache at least hourly even when the value is unchanged: a long-lived process
# skipping every write would otherwise never repair an evicted/flushed cache entry, silently
# reverting every other worker to the default budget until a deploy.
_REWRITE_INTERVAL_SECONDS = 3600.0
_last_written: dict[str, tuple[int, float]] = {}

# Same reasoning for the interactive-demand marker, with a shorter memo: this value flips within a
# session rather than with a customer's GitHub plan, and a stale True only delays a budget the
# backfill was not using a moment ago. The rewrite interval stays well inside the marker's TTL so a
# steady stream of interactive calls keeps it alive.
_INTERACTIVE_MEMO_TTL_SECONDS = 10.0
_interactive_memo: dict[str, tuple[bool, float]] = {}
_INTERACTIVE_REWRITE_INTERVAL_SECONDS = 60.0
_interactive_last_written: dict[str, float] = {}


def observed_core_limit_cache_key(installation_id: str) -> str:
    return f"github_egress:observed_core_limit:{installation_id}"


def interactive_demand_cache_key(installation_id: str) -> str:
    return f"github_egress:interactive_demand:{installation_id}"


def installation_id_from_key(key: str) -> str:
    """Inverse of :func:`github_installation_key` — the key shape lives in this pair only."""
    return key.rpartition(":")[2]


def get_observed_core_limit(installation_id: str) -> int | None:
    """The installation's observed core limit, or ``None`` when unobserved or implausible.

    Best-effort by construction: cache failures and junk values fall back to ``None`` (the settings
    defaults) — the limiter must never take a request down with it.
    """
    now = time.monotonic()
    memoized = _observed_memo.get(installation_id)
    if memoized is not None and now - memoized[1] < _OBSERVED_MEMO_TTL_SECONDS:
        return memoized[0]
    try:
        cached = cache.get(observed_core_limit_cache_key(installation_id))
    except Exception:
        cached = None
    observed = (
        cached
        if isinstance(cached, int) and not isinstance(cached, bool) and cached >= _SANE_MIN_OBSERVED_LIMIT
        else None
    )
    _observed_memo[installation_id] = (observed, now)
    return observed


def _write_observed_core_limit(key: str, limit: int, socket_timeout: float | None) -> None:
    backend = caches["default"]
    if socket_timeout is None or not isinstance(backend, RedisCache):
        cache.set(key, limit, OBSERVED_CORE_LIMIT_TTL_SECONDS)
        return
    location = settings.CACHES["default"]["LOCATION"]
    client = get_client(
        location[0] if isinstance(location, (list, tuple)) else location,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_timeout,
    )
    client.connection_pool.set_retry(Retry(NoBackoff(), 0))
    backend.set(key, limit, OBSERVED_CORE_LIMIT_TTL_SECONDS, client=client)


def remember_observed_core_limit(
    installation_id: str | None,
    response: "requests.Response",
    *,
    socket_timeout: float | None = None,
    persist: bool = True,
) -> bool:
    """Persist the tier from a *successful installation-token* response's headers.

    Called from ``GitHubIntegrationBase.api_request`` — the one place that knows the response was
    metered against the installation. Responses from other principals sharing the installation id
    (App-JWT refreshes on the App's budget, user-to-server calls on the user's 5k budget) and
    error responses (a 401 reports the unauthenticated 60-limit) must never feed the budget, so
    only 2xx ``core`` observations above the sanity floor count.
    """
    if not installation_id or not (200 <= response.status_code < 300):
        return False
    headers = response.headers
    # Require the explicit header — a response missing it is no proof the limits are core's.
    if headers.get("x-ratelimit-resource") != "core":
        return False
    try:
        limit = int(headers.get("x-ratelimit-limit", ""))
    except (TypeError, ValueError):
        return False
    if limit < _SANE_MIN_OBSERVED_LIMIT:
        return False
    now = time.monotonic()
    _observed_memo[installation_id] = (limit, now)
    if persist:
        persist_observed_core_limit(installation_id, socket_timeout=socket_timeout)
    return True


def persist_observed_core_limit(installation_id: str, *, socket_timeout: float | None = None) -> None:
    memoized = _observed_memo.get(installation_id)
    if memoized is None:
        return
    limit, now = memoized
    if limit is None:
        return
    written = _last_written.get(installation_id)
    if written is not None and written[0] == limit and now - written[1] < _REWRITE_INTERVAL_SECONDS:
        return
    try:
        _write_observed_core_limit(observed_core_limit_cache_key(installation_id), limit, socket_timeout)
        _last_written[installation_id] = (limit, now)
    except Exception:
        pass


def note_interactive_demand(installation_id: str | int) -> None:
    """Record that interactive traffic is using this installation's ``core`` budget.

    Called on the attempt, not on the outcome: a denied interactive call is the strongest evidence
    that the reserve is needed, so it has to count. Best-effort — a cache failure leaves the budget
    unreserved, which is what an installation with no interactive traffic gets anyway.
    """
    key = str(installation_id)
    now = time.monotonic()
    _interactive_memo[key] = (True, now)
    last_written = _interactive_last_written.get(key)
    if last_written is not None and now - last_written < _INTERACTIVE_REWRITE_INTERVAL_SECONDS:
        return
    try:
        cache.set(interactive_demand_cache_key(key), True, INTERACTIVE_DEMAND_TTL_SECONDS)
        _interactive_last_written[key] = now
    except Exception:
        pass


def has_interactive_demand(installation_id: str) -> bool:
    """Whether interactive traffic used this installation's ``core`` budget recently.

    An unreachable cache answers ``True``. Every other best-effort read here degrades toward the
    safer default, and the safer default for a reserve that protects user-facing traffic is to keep
    it — the cost is a slower backfill, against starving an interactive call.
    """
    now = time.monotonic()
    memoized = _interactive_memo.get(installation_id)
    if memoized is not None and now - memoized[1] < _INTERACTIVE_MEMO_TTL_SECONDS:
        return memoized[0]
    try:
        present = bool(cache.get(interactive_demand_cache_key(installation_id)))
    except Exception:
        return True
    _interactive_memo[installation_id] = (present, now)
    return present


def _hourly_budget() -> int:
    return int(getattr(settings, "GITHUB_EGRESS_HOURLY_BUDGET", _DEFAULT_HOURLY_BUDGET))


def _per_minute_budget() -> int:
    return int(getattr(settings, "GITHUB_EGRESS_PER_MINUTE_BUDGET", _DEFAULT_PER_MINUTE_BUDGET))


def _tier_budgets(observed_limit: int | None) -> tuple[int, int]:
    """``(hourly, per_minute)`` for an installation, scaled to its observed core limit.

    The settings are operator ceilings honored for every installation; the observed tier can only
    lower the hourly budget below them (budgeting *over* the provider's real limit would defeat the
    limiter). 90% of the observed limit leaves room for drift; the minute cap scales as hourly/18
    so the hour can't drain faster than ~18 minutes. The 150 floor cushions only the scaled term
    (small tiers stay usable in bursts) — an explicit per-minute setting below it still wins,
    because operator ceilings are absolute.
    """
    hourly = _hourly_budget()
    if observed_limit is not None and observed_limit > 0:
        hourly = min(hourly, int(observed_limit * 0.9))
    per_minute = min(_per_minute_budget(), max(150, hourly // 18))
    return hourly, per_minute


# Both rates are enforced together — the per-minute rate smooths bursts, the hourly rate caps total
# spend. Registered as a provider so budgets are read at acquire time (settings + the observed tier
# for the key's installation), not frozen at import.
def _github_policy(key: str) -> RatePolicy:
    installation_id = installation_id_from_key(key)
    hourly, per_minute = _tier_budgets(get_observed_core_limit(installation_id))
    return RatePolicy(
        limits=((per_minute, 60.0), (hourly, 3600.0)),
        in_memory_divider=4,
        reserve=DEFAULT_RESERVE if has_interactive_demand(installation_id) else _IDLE_RESERVE,
        scope_in_metrics=True,
    )


register_policy(GITHUB_DOMAIN, _github_policy)

# Static budgets, no observed-limit persistence: GitHub's search rate limits are fixed regardless
# of the account's plan tier (unlike core), so there is no tier to observe. Both sit just under
# GitHub's real per-installation ceilings (10/min and 30/min) so our reactive backoff absorbs
# drift. The default reserve ladder applies, so BATCH/NORMAL callers still shed first as the window fills.
register_policy(GITHUB_CODE_SEARCH_DOMAIN, RatePolicy(limits=((8, 60.0),), in_memory_divider=4, scope_in_metrics=True))
register_policy(GITHUB_SEARCH_DOMAIN, RatePolicy(limits=((27, 60.0),), in_memory_divider=4, scope_in_metrics=True))


def github_installation_key(
    installation_id: str | int, *, resource: GitHubRateResource = GitHubRateResource.CORE
) -> str:
    """Limiter key for one GitHub App installation and one metered resource — the unit GitHub's
    budget is scoped to. The resource picks the domain (its own counter); the scope stays the
    installation."""
    return f"{_RESOURCE_DOMAINS[resource]}:installation:{installation_id}"


def _agent_read_policy(key: str) -> RatePolicy:
    shared_key = key.replace("github_agent_read", "github", 1)
    shared = resolve_policy(shared_key)
    limits = shared.limits
    if shared_key.startswith(f"{GITHUB_DOMAIN}:"):
        hourly, per_minute = _tier_budgets(get_observed_core_limit(installation_id_from_key(key)) or 5000)
        limits = ((per_minute, 60.0), (hourly, 3600.0))
    return RatePolicy(
        limits=tuple((max(1, count // 10), window) for count, window in limits),
        in_memory_divider=4,
        scope_in_metrics=True,
    )


register_policy("github_agent_read", _agent_read_policy)
register_policy("github_agent_read_search", _agent_read_policy)
register_policy("github_agent_read_code_search", _agent_read_policy)
register_policy(
    "github_agent_mint",
    per_minute_and_hourly_policy(
        per_minute_setting="GITHUB_AGENT_MINT_PER_MINUTE",
        per_minute_default=30,
        hourly_setting="GITHUB_AGENT_MINT_PER_HOUR",
        hourly_default=300,
    ),
)


def github_agent_read_key(installation_id: str | int, *, resource: GitHubRateResource) -> str:
    return github_installation_key(installation_id, resource=resource).replace("github", "github_agent_read", 1)


def _note_demand_if_interactive(installation_id: str | int, priority: Priority, resource: GitHubRateResource) -> None:
    """Stamp the demand marker for a non-BATCH ``core`` call.

    Scoped to ``core`` because only the core policy consults the marker; the two search budgets are
    static and metered on their own counters, so search demand says nothing about core headroom.
    """
    if resource is GitHubRateResource.CORE and priority is not Priority.BATCH:
        note_interactive_demand(installation_id)


async def acquire_github_installation(
    installation_id: str | int,
    n: int = 1,
    *,
    priority: Priority = Priority.NORMAL,
    source: str = "unknown",
    resource: GitHubRateResource = GitHubRateResource.CORE,
) -> bool:
    """Reserve ``n`` requests against an installation's budget for ``resource``. Returns False when the
    budget (or this ``priority``'s reserved floor) is exhausted — back off and retry rather than
    calling GitHub."""
    _note_demand_if_interactive(installation_id, priority, resource)
    return await get_outbound_rate_limiter().acquire(
        github_installation_key(installation_id, resource=resource), n, priority=priority, source=source
    )


def consume_github_installation_sync(
    installation_id: str | int,
    n: int = 1,
    *,
    priority: Priority = Priority.NORMAL,
    source: str = "unknown",
    resource: GitHubRateResource = GitHubRateResource.CORE,
) -> bool:
    """Sync variant of :func:`acquire_github_installation` for callers outside an event loop (e.g. the
    warehouse source iterator, which runs in a thread pool)."""
    _note_demand_if_interactive(installation_id, priority, resource)
    return get_outbound_rate_limiter().consume_sync(
        github_installation_key(installation_id, resource=resource), n, priority=priority, source=source
    )


def github_installation_pace_seconds(
    installation_id: str | int,
    *,
    priority: Priority = Priority.NORMAL,
    resource: GitHubRateResource = GitHubRateResource.CORE,
) -> float:
    """Seconds to wait before the next call on this installation's budget for ``resource``.

    For a caller that can wait rather than be shed, such as a bulk import walking pages. Zero means
    the budget has room to spare. See ``OutboundRateLimiter.pace_seconds`` for what the wait means
    and why it is not a wait for a reset.
    """
    return get_outbound_rate_limiter().pace_seconds(
        github_installation_key(installation_id, resource=resource), priority=priority
    )
