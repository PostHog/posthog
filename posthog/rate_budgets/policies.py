"""Rate budget policies and their registry.

A *policy* is a budget shared across every worker process: one or more ``(count, period_seconds)``
limits on a limiter key. Keys are shaped ``"{prefix}:{rest}"``, for example
``"warehouse_cdp_producer:team:42"``, and resolve to a policy by their prefix (the first segment).

Policies are registered as *providers*, a callable that receives the full limiter key and returns
a policy, so a budget can be read from settings at resolve time (not frozen at import) and can vary
per scope. Pass a plain policy for a static budget. This module is backend-agnostic (no Redis, no
limiter library), which keeps the limiter backend swappable.
"""

from collections.abc import Callable
from dataclasses import dataclass
from math import floor
from typing import ClassVar

# (count, period_seconds) is one rate constraint. A policy may carry several; they are all enforced
# together, so you can cap the hour AND smooth per-minute bursts on the same key.
RateLimit = tuple[int, float]


@dataclass(frozen=True)
class BudgetPolicy:
    """A budget: one or more ``(count, period_seconds)`` limits enforced together.

    ``in_memory_divider`` shrinks the per-process fallback budget used when Redis is unavailable:
    each process would otherwise get the full budget, so N processes together would allow N× the
    shared limit. The fallback is best-effort only. The consumer's reactive backoff (e.g. honoring
    a 429) is the real backstop.
    """

    limits: tuple[RateLimit, ...]
    in_memory_divider: int = 1
    # Set by a subclass that adds lanes or metrics on top, such as the egress RatePolicy. The
    # engine's own admission then refuses its keys, so callers cannot skip that binding.
    needs_binding: ClassVar[bool] = False

    def __post_init__(self) -> None:
        # A policy with no limits would let every call through, defeating the point. Reject it at
        # definition time rather than surfacing an opaque "min() arg is empty" deep in the facade.
        if not self.limits:
            raise ValueError("A rate budget policy must declare at least one (count, period_seconds) limit")
        for _count, period_seconds in self.limits:
            # The backend counts whole-second windows, so a fractional period would be enforced
            # shorter than declared while the pacing helpers still used the declared one.
            if period_seconds < 1 or period_seconds != int(period_seconds):
                raise ValueError(f"period_seconds must be a whole number of seconds >= 1, got {period_seconds}")


def held_back_units(hold_back: float, count: int) -> int:
    """Units of a window of size ``count`` a call with ``hold_back`` must leave free.

    floor (not round/ceil) so a 0 fraction holds back exactly 0 and a call without a hold-back may
    use the full window. Single source for admission (backend), weight validation and the admission
    interval (facade), so the three can't drift.
    """
    return floor(hold_back * count)


PolicyProvider = Callable[[str], BudgetPolicy]

_REGISTRY: dict[str, PolicyProvider] = {}


def register_policy(prefix: str, policy: BudgetPolicy | PolicyProvider) -> None:
    """Register the budget for a key prefix. Pass a ``BudgetPolicy`` for a static budget, or a
    callable taking the full limiter key to resolve it lazily (e.g. from settings, or per scope)
    on each acquire."""
    if isinstance(policy, BudgetPolicy):
        _REGISTRY[prefix] = lambda _key: policy
    else:
        _REGISTRY[prefix] = policy


def resolve_policy(key: str) -> BudgetPolicy:
    prefix, sep, _rest = key.partition(":")
    if not sep or not prefix:
        raise ValueError(f"Malformed limiter key '{key}'; expected '{{prefix}}:{{scope}}:{{id}}'")
    provider = _REGISTRY.get(prefix)
    if provider is None:
        raise ValueError(
            f"No rate budget policy registered for prefix '{prefix}' (key '{key}'); "
            "register one with register_policy() before using this key"
        )
    return provider(key)
