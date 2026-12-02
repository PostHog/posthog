"""Per-scout rolling spend limits (`SignalScoutConfig.spend_limit_usd` / `spend_limit_window`).

The one read of what a scout spent inside its window, shared by the coordinator (which leaves an
over-limit scout off the due list) and `run_gates.check_scout_spend_limit` (which refuses an
off-schedule run). Spend comes from `SignalScoutRun.total_spend`, which the task cost updates keep
current, so no new accounting is involved.

The limit is soft. It is checked before a run starts and never during one, so a scout can go over
by the cost of one run.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.db.models import Q, Sum
from django.utils import timezone

from posthog.dataclasses import frozen

from products.signals.backend.models import SignalScoutConfig, SignalScoutRun
from products.signals.backend.scout_harness.limits import SCOUT_TRIAL_METADATA_KEY

SPEND_LIMIT_WINDOWS: dict[str, timedelta] = {
    SignalScoutConfig.SpendLimitWindow.DAY: timedelta(days=1),
    SignalScoutConfig.SpendLimitWindow.WEEK: timedelta(days=7),
    SignalScoutConfig.SpendLimitWindow.MONTH: timedelta(days=30),
}

# `SignalScoutRun.total_spend` is stored in USD cents.
_CENTS_PER_USD = Decimal(100)


@frozen
class ScoutSpendLimitState:
    limit_usd: Decimal
    window: str
    spend_in_window_usd: Decimal

    @property
    def reached(self) -> bool:
        return self.spend_in_window_usd >= self.limit_usd


def has_spend_limit(config: SignalScoutConfig) -> bool:
    return config.spend_limit_usd is not None and config.spend_limit_window in SPEND_LIMIT_WINDOWS


def spend_limit_states(
    configs: Iterable[SignalScoutConfig], *, now: datetime | None = None
) -> dict[UUID, ScoutSpendLimitState]:
    """The window spend of every config in `configs` that has a limit, keyed by config pk.

    One grouped query, with one conditional sum per window, so configs with different windows share
    it. Configs without a limit are left out, and when none has one no query runs at all.

    A run with a null `total_spend` counts as zero. Private trial runs are left out, as they are
    from the spend overview.
    """
    limits = {
        config.pk: (Decimal(config.spend_limit_usd), str(config.spend_limit_window))
        for config in configs
        if config.spend_limit_usd is not None and config.spend_limit_window in SPEND_LIMIT_WINDOWS
    }
    if not limits:
        return {}
    now = now or timezone.now()
    starts = {str(window): now - length for window, length in SPEND_LIMIT_WINDOWS.items()}
    windows_in_use = {window for _, window in limits.values()}
    rows = (
        SignalScoutRun.all_teams.filter(
            scout_config_id__in=limits.keys(),
            created_at__gte=min(starts[window] for window in windows_in_use),
        )
        .exclude(metadata__has_key=SCOUT_TRIAL_METADATA_KEY)
        .values("scout_config_id")
        .annotate(
            **{
                f"spend_{window}": Sum("total_spend", filter=Q(created_at__gte=starts[window]))
                for window in windows_in_use
            }
        )
    )
    spend_cents: dict[UUID, dict[str, Any]] = {row["scout_config_id"]: dict(row) for row in rows}
    states: dict[UUID, ScoutSpendLimitState] = {}
    for pk, (limit_usd, window) in limits.items():
        cents = spend_cents.get(pk, {}).get(f"spend_{window}") or Decimal(0)
        states[pk] = ScoutSpendLimitState(
            limit_usd=limit_usd,
            window=window,
            spend_in_window_usd=cents / _CENTS_PER_USD,
        )
    return states


def over_spend_limit_config_ids(configs: Iterable[SignalScoutConfig], *, now: datetime | None = None) -> set[UUID]:
    """The pks of the configs in `configs` that are at or over their spend limit."""
    return {pk for pk, state in spend_limit_states(configs, now=now).items() if state.reached}
