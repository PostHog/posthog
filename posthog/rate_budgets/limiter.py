"""The rate budget limiter facade.

This is the only surface consumers should touch. Call ``acquire`` (async) or ``consume_sync``
with a limiter key whose prefix has a registered ``BudgetPolicy``; it returns True if the call fits
the shared budget, False if it would exceed it. Both are non-blocking, so the caller decides what
to do on False (back off and retry, defer, or drop). Consumers depend on this facade, never on the
backing library, so the algorithm and backend stay swappable.

``hold_back`` is the fraction of each window that must stay free for a call to be admitted, in
``[0, 1)``. All calls on a key draw from the same counter, and a call with a hold-back is denied
earlier as the window fills, which leaves the held-back headroom to calls without one. The egress
priority lanes in ``posthog/egress/limiter/`` are built on it.

``policy`` lets a binding that already resolved the key's policy (to pick its hold-back, say)
pass it in, so the provider runs once per call and both decisions see the same budget.
"""

import threading

from posthog.rate_budgets.backends import LimitsBackend
from posthog.rate_budgets.policies import BudgetPolicy, held_back_units, resolve_policy


def _resolved(key: str, policy: BudgetPolicy | None) -> BudgetPolicy:
    if policy is not None:
        return policy
    resolved = resolve_policy(key)
    if resolved.needs_binding:
        # An egress key admitted here would skip its lanes and its decision metric.
        raise ValueError(
            f"Key '{key}' belongs to a budget with its own binding, such as an egress domain; admit it there"
        )
    return resolved


def _validate_hold_back(hold_back: float) -> None:
    # 1.0 would hold back the whole window and deny the call forever.
    if not (0.0 <= hold_back < 1.0):
        raise ValueError(f"hold_back must be in [0, 1), got {hold_back}")


def _validate_weight(n: int, policy: BudgetPolicy, hold_back: float) -> None:
    if n < 1:
        raise ValueError(f"rate limiter weight must be >= 1, got {n}")
    for count, _ in policy.limits:
        floor = held_back_units(hold_back, count)
        if n + floor > count:
            # limits treats a weight larger than the limit as permanently unsatisfiable, so the
            # caller would back off forever rather than ever be granted. The held-back floor eats
            # into that headroom, so check the inflated weight, not just n. Fail loudly.
            raise ValueError(
                f"weight {n} plus held-back floor {floor} exceeds the limit {count}; it can never be granted"
            )


class RateBudgetLimiter:
    def __init__(self, backend: LimitsBackend | None = None) -> None:
        self._backend = backend or LimitsBackend()

    async def acquire(
        self, key: str, n: int = 1, *, hold_back: float = 0.0, policy: BudgetPolicy | None = None
    ) -> bool:
        """Reserve ``n`` units against ``key``'s budget. Returns False if it would exceed it, or would
        dip into the ``hold_back`` share of a window."""
        _validate_hold_back(hold_back)
        policy = _resolved(key, policy)
        _validate_weight(n, policy, hold_back)
        return await self._backend.acquire(key, policy, n, hold_back)

    def consume_sync(self, key: str, n: int = 1, *, hold_back: float = 0.0, policy: BudgetPolicy | None = None) -> bool:
        """Non-blocking sync variant for callers outside an event loop."""
        _validate_hold_back(hold_back)
        policy = _resolved(key, policy)
        _validate_weight(n, policy, hold_back)
        return self._backend.consume_sync(key, policy, n, hold_back)

    def pace_seconds(self, key: str, *, hold_back: float = 0.0, policy: BudgetPolicy | None = None) -> float:
        """Seconds to wait before the next call on ``key`` so it does not exhaust the budget.

        Advisory, and non-blocking like the rest of this facade: ``acquire`` and ``consume_sync``
        stay the authority on whether a call is admitted, and the caller owns the wait. Zero means
        the budget holds enough headroom that the call does not need to wait, which is the answer
        for any run short enough never to spend its share.

        A caller that cannot wait can ignore this. A caller that can, such as a bulk import walking
        pages, turns a budget it would otherwise exhaust (and then be shed from for the rest of the
        window) into a steady drip that stays admitted.
        """
        _validate_hold_back(hold_back)
        return self._backend.pace_seconds(key, _resolved(key, policy), hold_back)

    def admission_interval_seconds(
        self, key: str, *, hold_back: float = 0.0, policy: BudgetPolicy | None = None
    ) -> float:
        """Seconds between admissions that keep a steady caller inside its share of every window.

        Derived from the registered policy alone, so it holds when ``pace_seconds`` cannot yet see
        calls the caller admitted but has not consumed, and when the store is unavailable. A caller
        that keeps several calls in flight waits for whichever of the two is longer.
        """
        _validate_hold_back(hold_back)
        policy = _resolved(key, policy)
        return max(period / max(1, count - held_back_units(hold_back, count)) for count, period in policy.limits)


_limiter: RateBudgetLimiter | None = None
_limiter_lock = threading.Lock()


def get_rate_budget_limiter() -> RateBudgetLimiter:
    global _limiter
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:
                _limiter = RateBudgetLimiter()
    return _limiter
