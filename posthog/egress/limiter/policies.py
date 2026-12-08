"""Outbound egress rate policies and their registry.

A *policy* is a budget for calls leaving PostHog to a third-party API. Consumers identify a
budget with a limiter key shaped ``"{domain}:{scope}:{id}"`` (e.g. ``"github:installation:123"``);
the facade resolves the key to a policy by its ``domain`` (the first segment).

The budget engine is ``posthog/rate_budgets/``. This module adds the egress vocabulary on top of
it: priority lanes, the reserve that turns a lane into the engine's per-call ``hold_back``, and the
decision-metric scope. Egress policies live in the engine's one registry, so a key prefix names
one budget, egress or not.

Policies are registered as *providers* — a callable receiving the full limiter key and returning a
``RatePolicy`` — so a budget can be read from Django settings at resolve time (not frozen at import)
and can vary per scope (e.g. per GitHub installation tier). Pass a plain ``RatePolicy`` for a static
budget.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import ClassVar

from django.conf import settings

from posthog.rate_budgets import policies as rate_budget_policies
from posthog.rate_budgets.policies import BudgetPolicy


class Priority(Enum):
    """How sheddable a call is when the shared budget gets tight. All priorities draw from the SAME
    per-key counter — the lane only changes how much headroom must stay free for the call to be
    admitted, so deferrable bulk traffic (``BATCH``) is denied before critical traffic as the budget
    fills, without ever splitting the budget into separate buckets."""

    CRITICAL = "critical"  # may use the whole budget — never shed
    NORMAL = "normal"  # default — yields a small reserve to CRITICAL
    BATCH = "batch"  # deferrable bulk — yields the largest reserve, shed first


# BATCH calls are denied once 70% of a window is consumed, NORMAL at 90%, and CRITICAL may use the
# full budget. Every policy gets this ladder unless it passes its own, because a policy without a
# reserve admits every lane to the full budget and makes the caller's priority meaningless.
DEFAULT_RESERVE: Mapping[Priority, float] = MappingProxyType({Priority.BATCH: 0.30, Priority.NORMAL: 0.10})


@dataclass(frozen=True)
class RatePolicy(BudgetPolicy):
    """An engine budget (``limits`` and ``in_memory_divider``, see ``BudgetPolicy``) with lanes.

    A subclass rather than a wrapper so every domain keeps constructing ``RatePolicy(limits=...)``
    and the engine registry can hold it unchanged.

    ``reserve`` maps a :class:`Priority` to the fraction of each window's budget that must remain
    free for a call of that priority to be admitted. It defaults to :data:`DEFAULT_RESERVE`. A
    priority absent from the map reserves nothing (0.0), so ``reserve={}`` admits every lane to the
    full budget. Pass it only for a domain with no higher-priority traffic to protect. Fractions are
    validated to ``[0, 1)`` (1.0 would reserve the whole window and deny the priority forever).

    ``scope_in_metrics`` records the key's id segment as the ``scope`` label on the decision counter.
    Turn it on only for a domain whose scopes are few and stable, such as GitHub installations: a key
    scoped per PostHog team would add a metric series per team.
    """

    reserve: Mapping[Priority, float] = DEFAULT_RESERVE
    scope_in_metrics: bool = False
    needs_binding: ClassVar[bool] = True

    def __post_init__(self) -> None:
        super().__post_init__()
        for priority, fraction in self.reserve.items():
            if not (0.0 <= fraction < 1.0):
                raise ValueError(f"RatePolicy.reserve[{priority.name}] must be in [0, 1), got {fraction}")

    def reserve_fraction(self, priority: Priority) -> float:
        """Reserved-headroom fraction for ``priority``, passed to the engine as ``hold_back``. 0.0
        when the priority isn't configured."""
        return self.reserve.get(priority, 0.0)


PolicyProvider = Callable[[str], RatePolicy]


def per_minute_and_window_policy(
    *,
    per_minute_setting: str,
    per_minute_default: int,
    window_setting: str,
    window_default: int,
    window_seconds: float,
    reserve: Mapping[Priority, float] = DEFAULT_RESERVE,
) -> PolicyProvider:
    """A provider for a per-minute rate that smooths bursts and a longer window that caps total
    spend, such as a vendor's per-day limit (``window_seconds=86400``). Both counts are read from
    settings on each acquire so an override applies without a process restart. ``in_memory_divider``
    is 4 because a Redis outage leaves each worker process with its own counter."""

    def provider(_key: str) -> RatePolicy:
        return RatePolicy(
            limits=(
                (int(getattr(settings, per_minute_setting, per_minute_default)), 60.0),
                (int(getattr(settings, window_setting, window_default)), window_seconds),
            ),
            in_memory_divider=4,
            reserve=reserve,
        )

    return provider


def per_minute_and_hourly_policy(
    *,
    per_minute_setting: str,
    per_minute_default: int,
    hourly_setting: str,
    hourly_default: int,
    reserve: Mapping[Priority, float] = DEFAULT_RESERVE,
) -> PolicyProvider:
    """:func:`per_minute_and_window_policy` with an hourly window, the common budget."""
    return per_minute_and_window_policy(
        per_minute_setting=per_minute_setting,
        per_minute_default=per_minute_default,
        window_setting=hourly_setting,
        window_default=hourly_default,
        window_seconds=3600.0,
        reserve=reserve,
    )


def register_policy(domain: str, policy: RatePolicy | PolicyProvider) -> None:
    """Register the budget for a key domain. Pass a ``RatePolicy`` for a static budget, or a
    callable taking the full limiter key to resolve it lazily (e.g. from settings, or per scope)
    on each acquire."""
    rate_budget_policies.register_policy(domain, policy)


def resolve_policy(key: str) -> RatePolicy:
    policy = rate_budget_policies.resolve_policy(key)
    # A prefix registered straight on the engine has no lanes. Running it through the egress
    # limiter would admit every lane to the full window and record it as a vendor in the metric.
    if not isinstance(policy, RatePolicy):
        raise ValueError(
            f"Key '{key}' resolves to a rate budget, not an egress domain; "
            "use posthog.rate_budgets.limiter for it, or register a RatePolicy"
        )
    return policy
