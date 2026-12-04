"""The outbound egress rate limiter facade.

This is the only surface consumers should touch. Call ``acquire`` (async) or ``consume_sync``
with a limiter key whose domain has a registered ``RatePolicy``; it returns True if the call fits
the shared budget, False if it would exceed it. Both are non-blocking — the caller decides what to
do on False (back off and retry, defer, or drop). Consumers depend on this facade, never on the
backing library, so the algorithm/backend stays swappable.

The budget itself runs on the ``posthog/rate_budgets/`` engine. This facade turns a priority into
the engine's ``hold_back`` through the policy's reserve map and records every decision on the
egress decision metric.
"""

import threading

from posthog.egress.limiter.policies import Priority, RatePolicy, resolve_policy
from posthog.egress.observability.observability import record_outbound_decision
from posthog.rate_budgets.backends import LimitsBackend
from posthog.rate_budgets.limiter import RateBudgetLimiter


def _domain_of(key: str) -> str:
    # resolve_policy already validated the key shape, so the first segment is the domain.
    return key.partition(":")[0]


def _metric_scope(key: str, policy: RatePolicy) -> str:
    # The id segment: the value the domain's request counter records as its scope, so the two join.
    return key.rpartition(":")[2] if policy.scope_in_metrics else ""


class OutboundRateLimiter:
    def __init__(self, backend: LimitsBackend | None = None) -> None:
        self._budgets = RateBudgetLimiter(backend)

    def _record(self, key: str, policy: RatePolicy, priority: Priority, source: str, granted: bool) -> None:
        record_outbound_decision(
            domain=_domain_of(key),
            scope=_metric_scope(key, policy),
            source=source,
            priority=priority.value,
            granted=granted,
        )

    async def acquire(
        self, key: str, n: int = 1, *, priority: Priority = Priority.NORMAL, source: str = "unknown"
    ) -> bool:
        """Reserve ``n`` units against ``key``'s budget. Returns False if it would exceed it (or, for a
        lower ``priority``, would dip into the reserve owed to higher-priority traffic)."""
        policy = resolve_policy(key)
        granted = await self._budgets.acquire(key, n, hold_back=policy.reserve_fraction(priority), policy=policy)
        self._record(key, policy, priority, source, granted)
        return granted

    def consume_sync(
        self, key: str, n: int = 1, *, priority: Priority = Priority.NORMAL, source: str = "unknown"
    ) -> bool:
        """Non-blocking sync variant for callers outside an event loop."""
        policy = resolve_policy(key)
        granted = self._budgets.consume_sync(key, n, hold_back=policy.reserve_fraction(priority), policy=policy)
        self._record(key, policy, priority, source, granted)
        return granted

    def pace_seconds(self, key: str, *, priority: Priority = Priority.NORMAL) -> float:
        """Seconds to wait before the next call on ``key`` so it does not exhaust the budget.

        Advisory, like ``RateBudgetLimiter.pace_seconds``. It reads the same reserved floor admission
        does, so a ``BATCH`` caller paces off the share it may actually take.
        """
        policy = resolve_policy(key)
        return self._budgets.pace_seconds(key, hold_back=policy.reserve_fraction(priority), policy=policy)

    def admission_interval_seconds(self, key: str, *, priority: Priority = Priority.NORMAL) -> float:
        """Seconds between admissions that keep a steady caller inside its lane's share of every window.

        Derived from the registered policy alone, so it holds when ``pace_seconds`` cannot yet see
        calls the caller admitted but has not consumed, and when the store is unavailable. A caller
        that keeps several calls in flight waits for whichever of the two is longer.
        """
        policy = resolve_policy(key)
        return self._budgets.admission_interval_seconds(key, hold_back=policy.reserve_fraction(priority), policy=policy)


_limiter: OutboundRateLimiter | None = None
_limiter_lock = threading.Lock()


def get_outbound_rate_limiter() -> OutboundRateLimiter:
    global _limiter
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = OutboundRateLimiter()
    return _limiter
