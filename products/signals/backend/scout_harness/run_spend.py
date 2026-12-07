"""A scout's own recent spend, for the run prompt's *Your spend* block.

The feature is behind the `scouts-spend-awareness` flag. With it off, the prompt carries neither the
fixed *Spend* section nor the per-run block, so it is the same prompt as before the feature existed.
The runner stamps the resolved value on the run row and on both lifecycle events
(`spend_awareness`), so credits per run and emit and edit rates can be compared between the arms.

Spend comes from `SignalScoutRun.total_spend`, the same receipts `spend_limits.py` reads, so no new
accounting is involved. A scout run does not hold `signal_usage:read`, which is why the harness
reads the figures here instead of the scout reading them through `inbox-usage-get`.
"""

from __future__ import annotations

import statistics
from datetime import datetime
from decimal import Decimal

from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.models import SignalScoutRun
from products.signals.backend.pricing import SIGNALS_CREDITS_PER_DOLLAR
from products.signals.backend.scout_harness.limits import SCOUT_TRIAL_METADATA_KEY
from products.signals.backend.scout_harness.model_selection import project_flag_enabled
from products.tasks.backend.facade import api as tasks_facade

SCOUTS_SPEND_AWARENESS_FLAG = "scouts-spend-awareness"

# Below this many runs, a median and a quiet share say more about one odd run than about the scout.
MIN_RUNS_FOR_SPEND = 5

# A scout dispatched every 30 minutes runs 672 times in 14 days, so the cap only binds for a scout
# that workflows trigger far more often. It then describes the newest runs in the window.
MAX_RUNS_READ = 1000

# A run whose task is still going has partial spend, so only finished runs count.
_FINISHED_TASK_RUN_STATUSES = (
    tasks_facade.TaskRunStatus.COMPLETED,
    tasks_facade.TaskRunStatus.FAILED,
    tasks_facade.TaskRunStatus.CANCELLED,
)

# `SignalScoutRun.total_spend` is stored in USD cents.
_CENTS_PER_USD = Decimal(100)


@frozen
class ScoutRunSpend:
    runs: int
    total_cents: Decimal
    median_cents: Decimal
    # Runs that emitted no finding and authored or edited no report.
    quiet_runs: int

    @staticmethod
    def credits(cents: Decimal) -> int:
        return round(cents / _CENTS_PER_USD * SIGNALS_CREDITS_PER_DOLLAR)

    @staticmethod
    def usd(cents: Decimal) -> Decimal:
        return cents / _CENTS_PER_USD


def scout_spend_awareness_enabled(team: Team) -> bool:
    return project_flag_enabled(SCOUTS_SPEND_AWARENESS_FLAG, team)


def own_run_spend(team_id: int, skill_name: str, *, since: datetime) -> ScoutRunSpend | None:
    """The spend of the scout's finished runs created since `since`, or None when too few have recorded spend.

    Runs with no recorded spend are left out, because they carry no figure to read. Private trial
    runs are left out, as they are from the spend overview and the spend limits.
    """
    rows = list(
        SignalScoutRun.objects.unscoped()
        .filter(
            team_id=team_id,
            skill_name=skill_name,
            created_at__gte=since,
            total_spend__isnull=False,
            task_run__status__in=_FINISHED_TASK_RUN_STATUSES,
        )
        .exclude(metadata__has_key=SCOUT_TRIAL_METADATA_KEY)
        .order_by("-created_at")
        .values_list("total_spend", "emitted_count", "emitted_report_ids", "edited_report_ids")[:MAX_RUNS_READ]
    )
    if len(rows) < MIN_RUNS_FOR_SPEND:
        return None
    spends = [spend for spend, *_ in rows if spend is not None]
    return ScoutRunSpend(
        runs=len(rows),
        total_cents=sum(spends, Decimal(0)),
        median_cents=statistics.median(spends),
        quiet_runs=sum(1 for _, emitted, authored, edited in rows if not emitted and not authored and not edited),
    )
