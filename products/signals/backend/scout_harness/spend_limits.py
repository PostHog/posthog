"""Per-scout rolling spend limits (`SignalScoutConfig.spend_limit_usd` / `spend_limit_window`).

The one read of what a scout spent inside its window, shared by the coordinator (which leaves an
over-limit scout off the due list) and `run_gates.check_scout_spend_limit` (which refuses an
off-schedule run). Spend comes from `SignalScoutRun.total_spend`, which the task cost updates keep
current, so no new accounting is involved.

Every run of a scout counts, whatever started it: scheduled, Run now, a workflow, a report check, an
onboarding run, or a private trial. Its spend is in the window total, and it is refused when the scout
is at its limit.

The limit is soft. It is checked before a run starts and never during one, so a scout can go over
by the cost of one run. A private trial is checked once before it launches its runs, so it can go
over by the cost of the whole trial.

The feature is behind the `scouts-spend-limit` flag. `spend_limit_states` is the only read of a
stored limit, and it leaves out projects with the flag off. So turning the flag off stops
enforcement on every run path at once, and the config API reports no limit state.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.db.models import Q, Sum
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.models import SignalScoutConfig, SignalScoutRun
from products.signals.backend.scout_harness.model_selection import project_flag_enabled

# Gates setting a limit (config API) and honoring a stored one (every run path). The frontend reads
# the same key as `FEATURE_FLAGS.SCOUTS_SPEND_LIMIT`.
SCOUTS_SPEND_LIMIT_FLAG = "scouts-spend-limit"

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
    # Set only when `spend_limit_states` was asked for it and the scout is at its limit.
    resumes_at: datetime | None = None

    @property
    def reached(self) -> bool:
        return self.spend_in_window_usd >= self.limit_usd


def has_spend_limit(config: SignalScoutConfig) -> bool:
    return config.spend_limit_usd is not None and config.spend_limit_window in SPEND_LIMIT_WINDOWS


def scout_spend_limit_enabled(team: Team) -> bool:
    return project_flag_enabled(SCOUTS_SPEND_LIMIT_FLAG, team)


def _team_ids_with_spend_limits_enabled(team_ids: set[int]) -> set[int]:
    teams = Team.objects.filter(pk__in=team_ids).only("id", "uuid", "parent_team_id")
    return {team.id for team in teams if scout_spend_limit_enabled(team)}


def spend_limit_states(
    configs: Iterable[SignalScoutConfig], *, now: datetime | None = None, include_resumes_at: bool = False
) -> dict[UUID, ScoutSpendLimitState]:
    """The window spend of every config in `configs` that has a limit, keyed by config pk.

    One grouped query, with one conditional sum per window, so configs with different windows share
    it. Configs without a limit are left out, and when none has one no query runs at all. Configs of
    a project with the `scouts-spend-limit` flag off are left out too, which makes a stored limit inert.

    A run with a null `total_spend` counts as zero. Private trial runs count like every other run.

    With `include_resumes_at`, each state at its limit also carries `resumes_at` (see
    `_resume_times`), at the cost of one more query only when some config is at its limit.
    """
    limited = [config for config in configs if has_spend_limit(config)]
    if not limited:
        return {}
    enabled_team_ids = _team_ids_with_spend_limits_enabled({config.team_id for config in limited})
    limits = {
        config.pk: (Decimal(str(config.spend_limit_usd)), str(config.spend_limit_window))
        for config in limited
        if config.team_id in enabled_team_ids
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
    if include_resumes_at:
        resume_times = _resume_times({pk: state for pk, state in states.items() if state.reached}, starts)
        states = {pk: replace(state, resumes_at=resume_times.get(pk)) for pk, state in states.items()}
    return states


def _resume_times(reached: dict[UUID, ScoutSpendLimitState], starts: dict[str, datetime]) -> dict[UUID, datetime]:
    """The earliest time each reached scout's window spend drops below its limit, if it spends nothing more.

    Removes the scout's runs in the window oldest first until the rest sums below the limit. The run
    whose removal does it leaves the window one window length after it was created. An estimate,
    because a run in progress can still add cost.
    """
    if not reached:
        return {}
    rows = (
        SignalScoutRun.all_teams.filter(
            scout_config_id__in=reached.keys(),
            created_at__gte=min(starts[state.window] for state in reached.values()),
            total_spend__gt=0,
        )
        .order_by("created_at")
        .values_list("scout_config_id", "created_at", "total_spend")
    )
    runs: dict[UUID, list[tuple[datetime, Decimal]]] = {}
    for pk, created_at, cents in rows:
        if created_at >= starts[reached[pk].window]:
            runs.setdefault(pk, []).append((created_at, cents or Decimal(0)))
    resume_times: dict[UUID, datetime] = {}
    for pk, state in reached.items():
        limit_cents = state.limit_usd * _CENTS_PER_USD
        remaining = sum((cents for _, cents in runs.get(pk, [])), Decimal(0))
        for created_at, cents in runs.get(pk, []):
            remaining -= cents
            if remaining < limit_cents:
                resume_times[pk] = created_at + SPEND_LIMIT_WINDOWS[state.window]
                break
    return resume_times


def over_spend_limit_config_ids(configs: Iterable[SignalScoutConfig], *, now: datetime | None = None) -> set[UUID]:
    """The pks of the configs in `configs` that are at or over their spend limit."""
    return {pk for pk, state in spend_limit_states(configs, now=now).items() if state.reached}
