"""
Policy for experiment precomputation: TTL schedule, job width, and the gates that
decide whether a query may use precomputed data at all.

Shared by the experiment query runner, the exposures query runner, and replay linkage.
"""

from datetime import UTC, datetime
from typing import Any, Optional

from django.db.models import Q

import posthoganalytics
from pydantic import BaseModel

from posthog.clickhouse.preaggregation.experiment_exposures_sql import SHARDED_EXPERIMENT_EXPOSURES_TABLE
from posthog.clickhouse.preaggregation.experiment_metric_events_sql import SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE
from posthog.constants import (
    EXPERIMENTS_METRIC_EVENTS_IN_ORDER_DEDUP_FEATURE_FLAG_KEY,
    EXPERIMENTS_PRECOMPUTE_PERSON_RESOLUTION_FEATURE_FLAG_KEY,
)
from posthog.models.deletion_targets import DEFAULT_DELETION_TARGETS
from posthog.models.team.team import Team

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
    TtlSchedule,
    parse_ttl_schedule,
)
from products.cohorts.backend.models.cohort import Cohort
from products.experiments.backend.facade.enums import PrecomputeSkipReason
from products.experiments.backend.hogql_queries.exposure_query_logic import has_activation_config
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig

# Variable TTL for experiment exposure lazy computation. Days 2-4 stay
# recomputable (18h, just under the ~24h warmer cadence) so the daily warmer
# folds in late-arriving exposure events before a window freezes. Freezing too
# early keeps a stale first_exposure_time and undercounts the metric window.
#
# A closed day changes only through late-arriving events and person merges, so
# yesterday's window needs far fewer rebuilds than today's. A run rebuilds every
# expired window before it reads it, and each rebuild scans raw events once per
# metric. A TTL shorter than the usual gap between runs makes every run pay for
# that scan.
#
# Exposures and metric events share this schedule. If exposures refreshed more
# often than metric events, a run would count newly exposed users without their
# conversions.
#
# The bands are UTC days because the executor builds UTC-day windows
# (`get_daily_windows`). With team-local bands, today's UTC window starts before
# local midnight for every team west of UTC and lands in the yesterday band, so
# today's results stay stale for 6 hours instead of 30 minutes.
DEFAULT_EXPOSURE_TTL_SECONDS = {
    "0d": 30 * 60,  # 30 min
    "1d": 6 * 60 * 60,  # 6 hours
    "4d": 18 * 60 * 60,  # 18 hours; covers windows 2-4 days old
    "default": 60 * 24 * 60 * 60,  # 60 days - data frozen
}

# Cap on merged precompute job width. Without it, the frozen band (everything
# older than 4 days, one uniform TTL) merges into a single INSERT, so a cold or
# TTL-expired long-running experiment scans hundreds of days in one query. For
# high-volume teams that deterministically exceeds the per-query bytes-to-read
# cap or the 600s timeout and can never succeed. Seven days keeps the worst
# observed per-day scan rates comfortably under both limits, while creating far
# fewer jobs (and fewer rows per user to re-aggregate at read time) than daily
# chunks. Completed chunks persist, so a wide backfill converges across runs
# instead of failing atomically on every attempt.
PRECOMPUTE_MAX_WINDOW_DAYS = 7

# Spread frozen chunk expiries so an experiment's history does not expire all at once
# (see TtlSchedule.default_ttl_jitter_seconds). 14 days means roughly one chunk expiry
# per day for a months-long experiment; a larger value would only keep data on disk longer.
PRECOMPUTE_TTL_JITTER_SECONDS = 14 * 24 * 60 * 60

# Upper bound on how far past the experiment end a metric-events build may scan.
# retention_window_end is an unrestricted user-supplied integer; without a cap, a huge
# window would stretch the precompute horizon into thousands of daily jobs before the
# executor's timeout check. Past the cap the metric falls back to the direct scan.
METRIC_EVENTS_MAX_WINDOW_EXTENSION_SECONDS = 90 * 24 * 60 * 60  # 90 days


def _person_deletion_sweeps_precomputed_tables() -> bool:
    swept_tables = {target.data_table for target in DEFAULT_DELETION_TARGETS}
    return {SHARDED_EXPERIMENT_EXPOSURES_TABLE(), SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE()} <= swept_tables


def precompute_person_resolution_enabled(team: Team) -> bool:
    """
    Whether the precomputed tables follow person merges for the team. A build stores the
    distinct_id of each row, and a person-aggregated read resolves each row to its current person
    through `person_distinct_id_overrides`.

    A build that stores distinct_id has a different job hash, so the team's cached jobs are built
    again when the flag turns on. The read join aggregates all of the team's override rows on
    every read. Off, a build stores no distinct_id, and a read takes the person stored at build
    time and pays no join. Default-off and fail-safe: an absent or unevaluable flag keeps both off.

    The flag has no effect while person deletion does not sweep both precomputed tables. A
    distinct_id identifies a person directly, and a row that no sweep reaches keeps it after the
    person is deleted, until the row expires.
    """
    if not _person_deletion_sweeps_precomputed_tables():
        return False
    return project_flag_enabled(team, EXPERIMENTS_PRECOMPUTE_PERSON_RESOLUTION_FEATURE_FLAG_KEY)


def metric_events_in_order_dedup_enabled(team: Team) -> bool:
    """
    Whether a precomputed metric-events read dedups replayed rows with aggregation in order: it
    groups by the sort columns of the table, so ClickHouse finishes each group as the rows stream
    past instead of holding every event of the metric in a hash table. Off, the read keeps the hash
    GROUP BY. Default-off and fail-safe: an absent or unevaluable flag keeps it off.
    """
    return project_flag_enabled(team, EXPERIMENTS_METRIC_EVENTS_IN_ORDER_DEDUP_FEATURE_FLAG_KEY)


def project_flag_enabled(team: Team, flag_key: str) -> bool:
    """A server-side flag that targets the project group, evaluated from the local flag cache."""
    return bool(
        posthoganalytics.feature_enabled(
            flag_key,
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id), "uuid": str(team.uuid)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )
    )


def experiment_precompute_ttl_schedule() -> TtlSchedule:
    return parse_ttl_schedule(
        DEFAULT_EXPOSURE_TTL_SECONDS,
        "UTC",
        max_window_days=PRECOMPUTE_MAX_WINDOW_DAYS,
        default_ttl_jitter_seconds=PRECOMPUTE_TTL_JITTER_SECONDS,
    )


# Minimum experiment runtime before auto-enabling precomputation. The
# today-window TTL (DEFAULT_EXPOSURE_TTL_SECONDS["0d"], 30 min) caches the
# entire current-day result, so for very young experiments freshly arriving
# exposures stay invisible until that TTL elapses. The gate scopes that
# trade-off to experiments where most of the data is already in past
# (frozen) windows. Bypassed by an explicit PrecomputationMode.PRECOMPUTED
# query override.
#
# Why 12h: it covers the workday in which users launch experiments. Users
# refresh the results page most often then, so that cache lag is most
# noticeable. After that, refreshes drop off and the cost saving from
# precomputation matters more than the freshness gap. 12h is also short enough
# that experiments hit the precomputed (fast) path on day two.
MIN_PRECOMPUTATION_DURATION_SECONDS = 12 * 60 * 60  # 12 hours


def experiment_has_min_runtime_for_precomputation(
    start_date: Optional[datetime],
    end_date: Optional[datetime],
) -> bool:
    """Return True when the experiment has been running for at least
    MIN_PRECOMPUTATION_DURATION_SECONDS.

    For running experiments, elapsed time is measured against now. For
    completed experiments (end_date in the past), the actual run length is
    used. A future end_date (planned end) is ignored so we don't credit
    runtime that hasn't happened yet.

    This is elapsed *runtime*, which is a different concept from the analysis
    window. It clamps to min(now, end_date), which is the opposite of
    experiment_window_end: there a future end_date wins for the query window,
    because no events exist after now. Keep the two rules separate, and do not
    fold this into the window primitive.
    """
    if start_date is None:
        return False
    now = datetime.now(UTC)
    effective_end = end_date if (end_date is not None and end_date <= now) else now
    return (effective_end - start_date).total_seconds() >= MIN_PRECOMPUTATION_DURATION_SECONDS


def _collect_cohort_ids(obj: Any) -> set[int]:
    """Cohort IDs referenced anywhere in a filter/criteria/metric JSON structure."""
    ids: set[int] = set()
    if isinstance(obj, dict):
        if obj.get("type") in ("cohort", "static-cohort", "precalculated-cohort"):
            value = obj.get("value")
            if isinstance(value, int | str):
                try:
                    ids.add(int(value))
                except ValueError:
                    pass
        for nested in obj.values():
            ids |= _collect_cohort_ids(nested)
    elif isinstance(obj, list):
        for item in obj:
            ids |= _collect_cohort_ids(item)
    return ids


def has_uncalculated_cohorts(team: Team, *filter_sources: Any) -> bool:
    """True when any cohort referenced in the given filter structures hasn't finished its
    first materialization (dynamic: no completed version; static: initial population running).

    A query against such a cohort reads its partially-inserted membership. The query succeeds
    but undercounts, with a skew that depends on insertion order. A precompute build in that
    state freezes the torn snapshot for the frozen-band TTL, so precompute must wait until the
    first calculation lands. A cohort with a completed version is safe even mid-recalculation,
    because reads pin the last complete version. Cohorts recalculate frequently, so a gate on
    is_calculating would disable precompute almost permanently.
    """
    ids: set[int] = set()
    for source in filter_sources:
        if source is None:
            continue
        if isinstance(source, BaseModel):
            source = source.model_dump()
        ids |= _collect_cohort_ids(source)
    if not ids:
        return False
    return Cohort.objects.filter(
        Q(is_static=False, version__isnull=True) | Q(is_static=True, is_calculating=True),
        team__project_id=team.project_id,
        pk__in=ids,
        deleted=False,
    ).exists()


# Reasons that mean "do not precompute". The other PrecomputeSkipReason members explain a
# direct-path query that precompute was attempted for, so they must not gate the bool.
BLOCKING_PRECOMPUTE_SKIP_REASONS = frozenset(
    {
        PrecomputeSkipReason.OVERRIDE_DIRECT,
        PrecomputeSkipReason.TEAM_DISABLED,
        PrecomputeSkipReason.MIN_RUNTIME,
        PrecomputeSkipReason.ACTIVATION_CONFIG,
        PrecomputeSkipReason.COHORT_NOT_CALCULATED,
    }
)


def team_precompute_skip_reason(
    team: Team,
    config: TeamExperimentsConfig,
    experiment: Experiment,
    exposure_criteria: Any,
    *cohort_filter_sources: Any,
) -> Optional[PrecomputeSkipReason]:
    """The precompute gates that apply to every experiment query, shared by both runners."""
    if not config.experiment_precomputation_enabled:
        return PrecomputeSkipReason.TEAM_DISABLED
    if not experiment_has_min_runtime_for_precomputation(experiment.start_date, experiment.end_date):
        return PrecomputeSkipReason.MIN_RUNTIME
    # Activation-mode exposures can't be cached per day: the flag→activation ordering
    # crosses bucket boundaries.
    if has_activation_config(exposure_criteria):
        return PrecomputeSkipReason.ACTIVATION_CONFIG
    if has_uncalculated_cohorts(team, exposure_criteria, *cohort_filter_sources):
        return PrecomputeSkipReason.COHORT_NOT_CALCULATED
    return None
