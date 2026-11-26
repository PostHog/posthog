import copy
import json
import math
import time
import uuid
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.db import DEFAULT_DB_ALIAS
from django.db.models import Q
from django.utils import timezone as django_timezone

import redis as redis_lib
import structlog
from clickhouse_driver.errors import ServerException
from dateutil.relativedelta import relativedelta
from prometheus_client import Counter
from temporalio.exceptions import CancelledError

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.constants import MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY, get_default_hogql_global_settings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.models import Table
from posthog.hogql.database.schema.experiment_exposures_preaggregated import ExperimentExposuresPreaggregatedTable
from posthog.hogql.database.schema.experiment_metric_events_preaggregated import (
    ExperimentMetricEventsPreaggregatedTable,
)
from posthog.hogql.database.schema.marketing_conversions_preaggregated import MarketingConversionsPreaggregatedTable
from posthog.hogql.database.schema.marketing_costs_preaggregated import MarketingCostsPreaggregatedTable
from posthog.hogql.database.schema.marketing_touchpoints_preaggregated import MarketingTouchpointsPreaggregatedTable
from posthog.hogql.database.schema.preaggregation_results import PreaggregationResultsTable
from posthog.hogql.database.schema.series_values_preaggregated import SeriesValuesPreaggregatedTable
from posthog.hogql.database.schema.web_goals_preaggregated import WebGoalsPreaggregatedTable
from posthog.hogql.database.schema.web_overview_preaggregated import WebOverviewPreaggregatedTable
from posthog.hogql.database.schema.web_sessions_preaggregated import WebSessionsPreaggregatedTable
from posthog.hogql.database.schema.web_stats_frustration_preaggregated import WebStatsFrustrationPreaggregatedTable
from posthog.hogql.database.schema.web_stats_paths_preaggregated import WebStatsPathsPreaggregatedTable
from posthog.hogql.database.schema.web_stats_preaggregated import WebStatsPreaggregatedTable
from posthog.hogql.database.schema.web_vitals_paths_preaggregated import WebVitalsPathsPreaggregatedTable
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.placeholders import replace_placeholders
from posthog.hogql.printer import prepare_and_print_ast

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.preaggregation.sql import DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE
from posthog.clickhouse.query_tagging import tags_context
from posthog.dataclasses import frozen
from posthog.models.event.new_events_schema import events_read_settings, use_new_events_schema
from posthog.models.team import Team
from posthog.models.team.event_retention import events_retention_months_for_team
from posthog.settings import DEBUG, HOGQL_INCREASED_MAX_EXECUTION_TIME, TEST
from posthog.utils import relative_date_parse_with_delta_mapping

from products.analytics_platform.backend.lazy_computation.computation_notifications import (
    has_ch_query_started,
    is_ch_query_alive,
    job_channel,
    publish_job_completion,
    set_ch_query_started,
    subscribe_to_jobs,
)
from products.analytics_platform.backend.models import PreaggregationJob

if TYPE_CHECKING:
    from posthog.hogql.database.database import Database

logger = structlog.get_logger(__name__)

# Default TTL for lazy computed data (how long before ClickHouse deletes it)
DEFAULT_TTL_SECONDS = 7 * 24 * 60 * 60  # 7 days

# ClickHouse data outlives the PG job by this amount. This prevents races where we fetch a job in PG, use it, but while
# waiting for something else, it expires and is deleted in clickhouse.
EXPIRY_BUFFER_SECONDS = 48 * 60 * 60  # 48 hours

# How long a ClickHouse row can survive past its job's expires_at plus EXPIRY_BUFFER_SECONDS. Date-typed tables
# get one extra day (see `_get_ch_expires_at`), and the TTL drops whole daily parts only (`ttl_only_drop_parts=1`,
# partitioned by the day of expires_at), which can take up to one more day. The retention cap subtracts this margin
# so that the rows are gone before their window passes the events-retention floor.
RETENTION_EXPIRY_MARGIN = timedelta(days=2)

# Waiting configuration for pending jobs
DEFAULT_WAIT_TIMEOUT_SECONDS = 180  # 3 minutes
DEFAULT_POLL_INTERVAL_SECONDS = 1.0  # Initial poll interval (doubles each iteration)
DEFAULT_MAX_POLL_INTERVAL_SECONDS = 30.0  # Cap for exponential backoff
DEFAULT_RETRIES = 1  # Maximum retry attempts for failed jobs

# How long to wait for another executor to insert a job, before we assume it has failed.
# With CH heartbeat liveness, this mainly covers the gap between CH start marker and
# poll_query_performance first picking it up (~2-4 seconds). Conservative default.
DEFAULT_STALE_PENDING_THRESHOLD_SECONDS = 60  # 1 minute

# Grace period before declaring a job "not started" as stale. Covers executor boot time.
DEFAULT_CH_START_GRACE_PERIOD_SECONDS = 60  # 1 minute

# Quorum for INSERT queries. "auto" = majority of replicas must acknowledge writes before
# the INSERT returns. This ensures data is replicated before the subsequent SELECT reads it,
# preventing stale reads from hitting a replica that hasn't received the data yet.
# Disabled in tests AND local dev (DEBUG) — both run against a single-node ClickHouse
# where `insert_quorum=auto` waits 600s for an acknowledgement that never comes (the local
# replica writes immediately but ClickHouse still blocks on the quorum protocol).
PREAGGREGATION_INSERT_QUORUM: str | int = 0 if TEST or DEBUG else "auto"

# How long a quorum INSERT waits for replica acknowledgements before failing.
# ClickHouse's default is 600s, which turns any quorum breakage (dead replica,
# stale registration, ZK trouble) into ten-minute request hangs; the executor is
# built to treat failed inserts as retryable and callers fall back to the live
# query, so failing fast is strictly better. Part replication between two healthy
# colocated replicas is sub-second; 2s keeps a spurious-timeout margin while making
# a broken quorum cost two seconds instead of ten minutes. A false positive is
# cheap: the part is already written, the retry re-insert is idempotent under
# ReplacingMergeTree, and the caller falls back to the live query meanwhile.
# A quorum-wait expiry raises code 319 UNKNOWN_STATUS_OF_INSERT ("client must
# retry"), which is deliberately absent from NON_RETRYABLE_CLICKHOUSE_ERROR_CODES —
# distinct from 159 TIMEOUT_EXCEEDED (max_execution_time), which stays non-retryable.
PREAGGREGATION_INSERT_QUORUM_TIMEOUT_MS = 2 * 1000

# How long a quorum-skipping caller waits after building before its own read, so the
# parts can replicate (observed lag between colocated replicas is under a second).
# Zero in tests and local dev: the single-node ClickHouse there has no replica to lag.
PREAGGREGATION_REPLICATION_SETTLE_SECONDS: float = 0.0 if TEST or DEBUG else 1.0


# Mirrors the `lazy_computation.executed` structured log so the same outcomes
# (`success` / `timeout` / `non_retryable_error` / `max_retries_exceeded`) are
# countable in Prometheus without log-based aggregation.
#
# `cache_state` values:
#   - `hit`         → the request did no new work (no jobs created, no waits).
#   - `partial_hit` → the request had to do work but found pre-existing READY data.
#   - `miss`        → the request had to do work and found no pre-existing data.
#
# See README.md § Observability for example PromQL queries.
LAZY_COMPUTATION_EXECUTIONS_TOTAL = Counter(
    "lazy_computation_executions_total",
    "Lazy computation executor invocations, labeled by outcome / cache_state / table.",
    ["outcome", "cache_state", "table"],
)


# Per-job lifecycle counters. The executor framework processes jobs synchronously
# inside `execute()` — there is no background queue and PENDING is just "an INSERT
# is currently running in some pod". A point-in-time sample of PENDING rows can't
# answer "are we keeping up?" because finished jobs vanish from the live set as
# fast as new ones arrive. These counters are the queue-throughput primitive
# instead: subtract the rates to get net backlog growth, slice by `outcome` to
# see whether failures or staleness are climbing.
#
# `created.cache_state` mirrors the executor-level `lazy_computation_executions_total`
# label so a per-job rate can be attributed to the kind of execute() call that
# spawned it. Hits don't create anything, so only `miss` and `partial_hit` appear:
#   - `miss`        → execute() found no pre-existing READY data; every job in
#                     this counter slice is part of a fresh population.
#   - `partial_hit` → execute() found some pre-existing READY data; jobs here are
#                     top-ups filling the gaps.
# Use `rate(created{cache_state="miss"}) / rate(executions_total{cache_state="miss"})`
# to get average jobs per miss execution (i.e. average miss window size).
#
# `finished` outcomes:
#   - `ready`       → INSERT succeeded and wrote rows, row moved PENDING → READY.
#   - `ready_empty` → INSERT succeeded but wrote no rows, row moved PENDING → READY. Split out
#                     from `ready` because an empty window is only provisionally computed (see
#                     `TtlSchedule.empty_result_ttl_seconds`); a climbing share here means a
#                     source is lagging. Alert on `outcome=~"failed|stale"` rather than
#                     `outcome!="ready"`, and sum both ready labels for total successes.
#   - `failed`      → INSERT raised (retryable or non-retryable), row moved PENDING → FAILED.
#   - `stale`       → another waiter detected the owning executor crashed and marked
#                     the row FAILED via `_try_mark_stale_job_as_failed`.
#   - `expired`     → a create conflict found the blocking PENDING row past its own
#                     expires_at and marked it FAILED via `_try_fail_expired_pending_job`.
LAZY_COMPUTATION_JOBS_CREATED_TOTAL = Counter(
    "lazy_computation_jobs_created_total",
    "PreaggregationJob rows inserted in PENDING status (one per missing range, per executor).",
    ["cache_state", "table"],
)
LAZY_COMPUTATION_JOBS_FINISHED_TOTAL = Counter(
    "lazy_computation_jobs_finished_total",
    "PreaggregationJob rows that reached a terminal status, labeled by outcome and table.",
    ["outcome", "table"],
)

# Lost create races are otherwise invisible outside Postgres logs. A steady
# background rate is expected (the baseline warmer, the dimensional DAG, and SWR
# revalidation race on the same windows by design); a sustained elevated rate
# means either writers piling onto the same windows or a PENDING row past its
# own expires_at blocking a window it no longer serves.
LAZY_COMPUTATION_JOB_CREATE_CONFLICTS_TOTAL = Counter(
    "lazy_computation_job_create_conflicts_total",
    "PENDING job inserts skipped because a PENDING row already covers that (team, query_hash, range).",
    ["table"],
)


def _get_insert_settings(
    team_id: int,
    table: "LazyComputationTable",
    *,
    spill_to_disk: bool = False,
    read_after_write: bool = True,
    overrides: Mapping[str, int | str] | None = None,
    modifiers: HogQLQueryModifiers | None = None,
) -> dict:
    """Build ClickHouse settings for preaggregation INSERT queries.

    Starts from the same HogQLGlobalSettings defaults that execute_hogql_query
    uses for regular queries, then applies INSERT-specific overrides.

    `spill_to_disk` is opt-in per precompute kind: it only helps inserts whose
    GROUP BY hash table can grow large (high-cardinality breakdowns), and most
    kinds never approach the threshold, so callers enable it deliberately rather
    than paying for it everywhere.

    `read_after_write=False` drops the replica-quorum wait. Quorum's only job is
    the read-your-own-writes edge case: a SELECT issued right after this INSERT
    landing on a replica the part hasn't reached yet. A caller whose reads come
    minutes later (background builders) gets no consistency from it — only the
    failure mode where a downed or stale-registered replica turns every build
    into TOO_FEW_LIVE_REPLICAS until the cluster is repaired.

    `load_balancing` comes from the HogQL table that reads `table`, so the INSERT and the
    later SELECT choose replicas the same way. A table that sets none uses the profile default.

    `modifiers` are the ones the INSERT's SELECT was printed with. The native read settings follow the
    events table that SELECT reads, which a per-query modifier can switch away from the team's default.
    """
    settings = get_default_hogql_global_settings(team_id=team_id).model_dump(exclude_none=True)
    settings.pop("readonly", None)  # INSERTs need write access
    settings.update(
        {
            "max_execution_time": HOGQL_INCREASED_MAX_EXECUTION_TIME,
            "insert_quorum": PREAGGREGATION_INSERT_QUORUM if read_after_write else 0,
            "insert_quorum_timeout": PREAGGREGATION_INSERT_QUORUM_TIMEOUT_MS,
            # The executor marks a job READY as soon as the INSERT returns, so rows must be on the
            # shards by then — not sitting in the initiator's async distribution queue, where they
            # become visible to readers only minutes later. We set this per-insert rather than
            # relying on the cluster's global default, which is not guaranteed to be synchronous.
            # Uses the legacy name of `distributed_foreground_insert` (renamed in ClickHouse 23.x)
            # for version compatibility.
            "insert_distributed_sync": 1,
            **_read_table_load_balancing(table),
        }
    )
    settings.update(events_read_settings(use_new_events_schema(team_id, modifiers)))
    if spill_to_disk:
        # Spill heavy GROUP BYs to disk instead of OOMing. This is a spill
        # *threshold*, not a memory reservation — it lowers peak RAM (vs. holding
        # the whole hash table in memory), so it never over-commits the cluster.
        # High-traffic teams' breakdown inserts (e.g. frustration metrics) otherwise
        # build hash tables past the cluster memory limit and fail with
        # MEMORY_LIMIT_EXCEEDED.
        settings["max_bytes_before_external_group_by"] = MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY
    if overrides:
        settings.update(overrides)
    return settings


def retention_expires_at_cap(window_start: datetime, retention_months: int) -> datetime:
    """Latest job expires_at for a window under events retention.

    The ClickHouse rows of a job that expires at this cap are dropped by `window_start + retention_months`, which
    is when the window starts to fall behind the HogQL retention floor. Calendar months match the printer's
    `toIntervalMonth`.
    """
    return (
        window_start
        + relativedelta(months=retention_months)
        - timedelta(seconds=EXPIRY_BUFFER_SECONDS)
        - RETENTION_EXPIRY_MARGIN
    )


def retention_build_floor(retention_months: int, now: datetime | None = None) -> datetime:
    """First UTC day boundary whose windows can still be precomputed under events retention.

    Windows from this floor on get a capped expires_at that is still in the future. Earlier windows are neither
    built nor served from precompute, so readers must send ranges that start before the floor to the live query.
    """
    now = (now or django_timezone.now()).astimezone(UTC)
    earliest = (
        now
        - relativedelta(months=retention_months)
        + timedelta(seconds=EXPIRY_BUFFER_SECONDS)
        + RETENTION_EXPIRY_MARGIN
    )
    floor = datetime(earliest.year, earliest.month, earliest.day, tzinfo=UTC)
    if floor < earliest:
        floor += timedelta(days=1)
    # Month arithmetic clamps to the last day of short months, so subtracting and adding the same number of months
    # does not always return to `now`. Step forward until a window at the floor gets an expiry in the future.
    while retention_expires_at_cap(floor, retention_months) <= now:
        floor += timedelta(days=1)
    return floor


def _ttl_jitter_offset(window_start: datetime, jitter_seconds: int) -> int:
    """Stable offset in [0, jitter_seconds) for a window, from its start date.

    sha256, not hash(): hash() is salted per process, and the offset must come out the same
    everywhere.
    """
    digest = hashlib.sha256(window_start.date().isoformat().encode()).digest()
    return int.from_bytes(digest[:8], "big") % jitter_seconds


@frozen
class TtlSchedule:
    """Maps time windows to TTL values based on their recency.

    Rules are (cutoff_datetime, ttl_seconds) pairs sorted by cutoff descending.
    A window matches the first rule where window_start >= cutoff. If no rule
    matches, default_ttl_seconds is used.

    `max_window_days` optionally caps how wide `split_ranges_by_ttl` will merge a
    single job, independent of TTL boundaries — so a caller bounds a high-cardinality
    team's GROUP BY by handing in a schedule with a tight cap, regardless of how old
    the requested window is. `None` leaves it uncapped.

    `settling_period_seconds` marks how long after `time_range_end` a window's data can
    still change (e.g. the 24h session pad in web analytics: sessions opened in the
    window keep evolving until they close). A job *computed before* the window settled
    (`time_range_end + settling_period`) captured in-motion data, so its freshness is
    capped at the settling moment regardless of the band TTL — it recomputes right when
    the data is complete instead of freezing an in-motion snapshot for a long band TTL.
    Jobs computed after the window settled keep the full band TTL. This matters for
    non-UTC teams, whose UTC-aligned edge windows can land in a long-TTL band while
    still settling. `None` disables the check.

    `invalidate_at_window_start` rejects jobs computed before their window starts once
    that start is reached, even within stale grace. A future window can be warmed in
    advance, but its snapshot must not hide new data after the window begins.

    `empty_result_ttl_seconds` caps the TTL of a job that wrote no rows. A zero-row insert is
    indistinguishable from a productive one at the SQL level, but it leaves the window only
    *provisionally* computed: either the source genuinely had no activity, or it hadn't been
    synced through the window yet (a paused or failed warehouse sync, a source that resumes
    after a billing limit). Coverage keys on the job existing rather than on rows existing (see
    `find_missing_contiguous_windows`), so an empty job holding a long band TTL freezes the
    window at zero for that whole TTL even once the data lands. Opt in when a caller reads from
    a source that can lag — data warehouse tables — and leave it `None` when empty genuinely
    means empty (event tables), since the cap trades recompute work for freshness. Note the cap
    bounds when the window is *recomputed*, not when a reader stops seeing zero: a caller serving
    stale within a grace (`stale_while_revalidate_seconds`) can hand back the empty window for up
    to the cap plus that grace.

    `empty_result_max_age_seconds` bounds *which* empty windows get that cap, measured from
    `time_range_end` to now. The cap only buys something while a sync could still deliver the
    window; past that, empty almost certainly means empty, and re-capping forever turns a 7-day
    band TTL into a 6-hourly rescan of history that will never change (~28x the insert work on a
    long warmer window). Windows older than this keep their full band TTL. `None` caps every
    empty window regardless of age.

    `default_ttl_jitter_seconds` spreads out when default-band (frozen) windows expire. A
    backfill builds every chunk on the same day, so with one uniform TTL the whole history
    expires at once and the next read must rebuild all of it. The jitter adds a stable
    per-window offset in [0, jitter) to the default TTL, so chunks expire days apart and a read
    only finds a chunk or two missing. The offset comes from the window's start date, not from
    randomness, so a rebuild gives each chunk the same offset again and chunks do not go back
    to expiring together. Rule-matched (recent) windows never get jitter. Opt in only for
    frozen, immutable data: jitter keeps data longer, which is safe only when the data cannot
    change. `None` disables it.

    `source_changed_at` is when the data a job reads last changed, for a caller that knows it (a
    warehouse table knows when its last sync finished). A job built before that moment did not see
    the change, so it stops being fresh then, whatever its band TTL says. The clock is only a proxy
    for this: a short TTL rebuilds windows whose source did not change, and a long one keeps a window
    whose source did. Stale grace still applies, so a reader keeps its rows until a refresher rebuilds.

    `source_change_max_age_seconds` bounds *which* windows a source change reaches, measured from
    `time_range_end` to `source_changed_at`. A sync re-reads many more days than it changes, so
    without the bound each sync would rebuild the whole history. `None` reaches every window.

    Use parse_ttl_schedule() to create from user-facing dict format.
    """

    rules: list[tuple[datetime, int]]
    default_ttl_seconds: int
    max_window_days: int | None = None
    settling_period_seconds: int | None = None
    empty_result_ttl_seconds: int | None = None
    empty_result_max_age_seconds: int | None = None
    default_ttl_jitter_seconds: int | None = None
    invalidate_at_window_start: bool = False
    source_changed_at: datetime | None = None
    source_change_max_age_seconds: int | None = None

    def get_ttl(self, window_start: datetime, *, jittered: bool = False) -> int:
        """TTL for a window. `jittered=True` adds the default-band jitter offset.

        Job creation and the freshness check must both pass `jittered=True`, or jobs get
        recomputed before they expire. `split_ranges_by_ttl` must not: it merges windows by
        comparing TTLs, and per-window offsets would break the merging.
        """
        for cutoff, ttl in self.rules:
            if window_start >= cutoff:
                return ttl
        ttl = self.default_ttl_seconds
        if jittered and self.default_ttl_jitter_seconds:
            ttl += _ttl_jitter_offset(window_start, self.default_ttl_jitter_seconds)
        return ttl

    def empty_result_expires_at(self, computed_at: datetime, window_end: datetime) -> datetime | None:
        """When a zero-row job for this window should expire, or None to keep the band TTL.

        A ceiling, never a floor: the caller takes `min` with the band expiry, so a short band
        (today's window) still comes back sooner than the cap.
        """
        if self.empty_result_ttl_seconds is None:
            return None
        if (
            self.empty_result_max_age_seconds is not None
            and (computed_at - window_end).total_seconds() > self.empty_result_max_age_seconds
        ):
            return None
        return computed_at + timedelta(seconds=self.empty_result_ttl_seconds)

    def source_change_expires_at(self, created_at: datetime, window_end: datetime) -> datetime | None:
        """When a job built at `created_at` stops being fresh because its source changed, or None."""
        if self.source_changed_at is None or created_at >= self.source_changed_at:
            return None
        if (
            self.source_change_max_age_seconds is not None
            and (self.source_changed_at - window_end).total_seconds() > self.source_change_max_age_seconds
        ):
            return None
        return self.source_changed_at

    @classmethod
    def from_seconds(
        cls,
        ttl_seconds: int,
        empty_result_ttl_seconds: int | None = None,
        empty_result_max_age_seconds: int | None = None,
    ) -> "TtlSchedule":
        return cls(
            rules=[],
            default_ttl_seconds=ttl_seconds,
            empty_result_ttl_seconds=empty_result_ttl_seconds,
            empty_result_max_age_seconds=empty_result_max_age_seconds,
        )


DEFAULT_TTL_SCHEDULE = TtlSchedule.from_seconds(DEFAULT_TTL_SECONDS)


def parse_ttl_schedule(
    ttl: int | dict[str, int],
    team_timezone: str = "UTC",
    max_window_days: int | None = None,
    settling_period_seconds: int | None = None,
    empty_result_ttl_seconds: int | None = None,
    empty_result_max_age_seconds: int | None = None,
    default_ttl_jitter_seconds: int | None = None,
    invalidate_at_window_start: bool = False,
    source_changed_at: datetime | None = None,
    source_change_max_age_seconds: int | None = None,
) -> TtlSchedule:
    """Parse a TTL specification into a TtlSchedule.

    Accepts either:
    - int: uniform TTL in seconds for all ranges
    - dict: maps date strings to TTL values in seconds. Keys are parsed using
      relative_date_parse (e.g. "7d" = 7 days ago, "24h" = 24 hours ago,
      "2026-02-15" = exact date). The "default" key sets the fallback TTL.

    Rules are evaluated most-recent-first: the first matching rule wins. For
    example, {"0d": 900, "7d": 86400, "default": 604800} means today's data
    gets 15 min TTL, last week gets 1 day, everything else gets 7 days.

    `max_window_days` is carried onto the resulting schedule to cap job width.

    Raises ValueError for unrecognized keys or non-positive TTL values.
    """
    # Validated like every other TTL on the schedule: 0 would expire a job the instant it is
    # created, leaving the executor to lean on its own no-infinite-loop guard instead.
    for name, seconds in (
        ("empty_result_ttl_seconds", empty_result_ttl_seconds),
        ("empty_result_max_age_seconds", empty_result_max_age_seconds),
        ("default_ttl_jitter_seconds", default_ttl_jitter_seconds),
        ("source_change_max_age_seconds", source_change_max_age_seconds),
    ):
        if seconds is not None and seconds <= 0:
            raise ValueError(f"{name} must be positive, got {seconds}")

    if isinstance(ttl, int):
        if ttl <= 0:
            raise ValueError(f"TTL must be positive, got {ttl}")
        return TtlSchedule(
            rules=[],
            default_ttl_seconds=ttl,
            max_window_days=max_window_days,
            settling_period_seconds=settling_period_seconds,
            empty_result_ttl_seconds=empty_result_ttl_seconds,
            empty_result_max_age_seconds=empty_result_max_age_seconds,
            default_ttl_jitter_seconds=default_ttl_jitter_seconds,
            invalidate_at_window_start=invalidate_at_window_start,
            source_changed_at=source_changed_at,
            source_change_max_age_seconds=source_change_max_age_seconds,
        )

    tz = ZoneInfo(team_timezone)
    rules: list[tuple[datetime, int]] = []
    default_ttl = DEFAULT_TTL_SECONDS

    for key, value in ttl.items():
        if value <= 0:
            raise ValueError(f"TTL value for key {key!r} must be positive, got {value}")
        if key == "default":
            default_ttl = value
        else:
            cutoff, delta_mapping, _ = relative_date_parse_with_delta_mapping(key, tz, always_truncate=True)
            # delta_mapping is None for ISO dates, non-empty for valid relative dates
            # (e.g. "7d" → {"days": 7}), and empty for unrecognized input
            if delta_mapping is not None and not delta_mapping:
                raise ValueError(
                    f"Unrecognized TTL schedule key: {key!r}. "
                    "Use relative dates (e.g. '7d', '24h'), ISO dates (e.g. '2026-02-15'), or 'default'."
                )
            rules.append((cutoff, value))

    rules.sort(key=lambda r: r[0], reverse=True)
    return TtlSchedule(
        rules=rules,
        default_ttl_seconds=default_ttl,
        max_window_days=max_window_days,
        settling_period_seconds=settling_period_seconds,
        empty_result_ttl_seconds=empty_result_ttl_seconds,
        empty_result_max_age_seconds=empty_result_max_age_seconds,
        default_ttl_jitter_seconds=default_ttl_jitter_seconds,
        invalidate_at_window_start=invalidate_at_window_start,
        source_changed_at=source_changed_at,
        source_change_max_age_seconds=source_change_max_age_seconds,
    )


def split_ranges_by_ttl(
    ranges: list[tuple[datetime, datetime]],
    schedule: TtlSchedule,
) -> list[tuple[datetime, datetime, int]]:
    """Split time ranges at TTL boundaries.

    Re-expands each range into daily windows, assigns a TTL per window, and
    merges consecutive windows with the same TTL. This prevents a single job
    from covering days with different TTL requirements.

    `schedule.max_window_days` additionally caps the merged job width: a merge
    also breaks when adding the next day would exceed it. This bounds a job's
    GROUP BY (independent of TTL and of how old the window is) so its hash table
    stays under the memory limit.
    """
    max_window_days = schedule.max_window_days
    result: list[tuple[datetime, datetime, int]] = []

    for range_start, range_end in ranges:
        windows = get_daily_windows(range_start, range_end)
        if not windows:
            continue

        current_start, current_end = windows[0]
        current_ttl = schedule.get_ttl(current_start)

        for window_start, window_end in windows[1:]:
            ttl = schedule.get_ttl(window_start)
            exceeds_cap = max_window_days is not None and (window_end - current_start) > timedelta(days=max_window_days)
            if ttl == current_ttl and not exceeds_cap:
                current_end = window_end
            else:
                result.append((current_start, current_end, current_ttl))
                current_start, current_end = window_start, window_end
                current_ttl = ttl

        result.append((current_start, current_end, current_ttl))

    return result


# ClickHouse TOO_MANY_SIMULTANEOUS_QUERIES. The pool refused the INSERT before it ran, so
# nothing was written and a later attempt can pick the build up where it left off.
TOO_MANY_SIMULTANEOUS_QUERIES_CODE = 202

# ClickHouse TIMEOUT_EXCEEDED. Under an `insert_deadline` it means the caller's time ran out, not that the
# build is broken.
TIMEOUT_EXCEEDED_CODE = 159

# ClickHouse error codes that should NOT be retried.
# These are errors where retrying will never help - the query itself is broken,
# or the user needs to change something about their request.
NON_RETRYABLE_CLICKHOUSE_ERROR_CODES = {
    62,  # SYNTAX_ERROR
    43,  # ILLEGAL_TYPE_OF_ARGUMENT
    53,  # TYPE_MISMATCH
    46,  # UNKNOWN_FUNCTION
    47,  # UNKNOWN_IDENTIFIER
    60,  # UNKNOWN_TABLE
    16,  # NO_SUCH_COLUMN_IN_TABLE
    # Timeout means the query is too expensive - retrying won't help,
    # and we want to surface this to the user so they can adjust their query.
    TIMEOUT_EXCEEDED_CODE,
    # Too many simultaneous queries means the cluster is overloaded.
    # Rather than adding to the load with retries, surface the error.
    TOO_MANY_SIMULTANEOUS_QUERIES_CODE,
    # The rows/bytes-to-read cap is deterministic for a given window: the data
    # won't shrink between attempts, so an immediate retry re-scans the same
    # terabytes only to fail the same way. Fail fast so the caller can fall
    # back or narrow the window.
    307,  # TOO_MANY_ROWS_OR_BYTES
    # An OOM won't succeed on an immediate retry with the same window — retrying just
    # adds memory pressure to a cluster that already signaled it's out of memory. Fail
    # fast so the caller can react (e.g. cap the team's window) and fall back.
    241,  # MEMORY_LIMIT_EXCEEDED
}


RESERVED_PLACEHOLDERS = {"time_window_min", "time_window_max"}


def _validate_no_reserved_placeholders(placeholders: dict[str, ast.Expr]) -> None:
    conflicting = RESERVED_PLACEHOLDERS & set(placeholders)
    if conflicting:
        raise ValueError(
            f"Cannot use reserved placeholder names: {conflicting}. "
            "time_window_min and time_window_max are automatically added per-job."
        )


def is_non_retryable_error(error: Exception) -> bool:
    """
    Check if an error should NOT be retried.

    Non-retryable errors are those where the query itself is invalid or the
    cluster is overloaded - retrying won't help and may make things worse.

    Transient errors (network issues, connection drops) are retryable since
    the server may recover.

    Walks the exception __cause__ chain to check wrapped errors (e.g., from wrap_query_error).
    """
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, ServerException) and current.code in NON_RETRYABLE_CLICKHOUSE_ERROR_CODES:
            return True
        current = current.__cause__
    return False


def _has_clickhouse_error_code(error: BaseException, code: int) -> bool:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, ServerException) and current.code == code:
            return True
        current = current.__cause__
    return False


# ClickHouse MEMORY_LIMIT_EXCEEDED. Surfaced on the result so callers can react to an OOM
# (e.g. cap a high-cardinality team's future inserts) instead of parsing error text.
MEMORY_LIMIT_EXCEEDED_CODE = 241


def is_memory_limit_error(error: Exception) -> bool:
    """True if the error (or any wrapped cause) is a ClickHouse MEMORY_LIMIT_EXCEEDED."""
    return _has_clickhouse_error_code(error, MEMORY_LIMIT_EXCEEDED_CODE)


def is_capacity_rejected_error(error: Exception) -> bool:
    """True if the error (or any wrapped cause) is a ClickHouse TOO_MANY_SIMULTANEOUS_QUERIES."""
    return _has_clickhouse_error_code(error, TOO_MANY_SIMULTANEOUS_QUERIES_CODE)


def is_timeout_error(error: Exception) -> bool:
    """True if the error (or any wrapped cause) is a ClickHouse TIMEOUT_EXCEEDED."""
    return _has_clickhouse_error_code(error, TIMEOUT_EXCEEDED_CODE)


class LazyComputationTable(StrEnum):
    """Allowed target tables for lazy-computed results."""

    PREAGGREGATION_RESULTS = "preaggregation_results"
    EXPERIMENT_EXPOSURES_PREAGGREGATED = "experiment_exposures_preaggregated"
    EXPERIMENT_METRIC_EVENTS_PREAGGREGATED = "experiment_metric_events_preaggregated"
    MARKETING_TOUCHPOINTS_PREAGGREGATED = "marketing_touchpoints_preaggregated"
    MARKETING_CONVERSIONS_PREAGGREGATED = "marketing_conversions_preaggregated"
    MARKETING_COSTS_PREAGGREGATED = "marketing_costs_preaggregated"
    WEB_OVERVIEW_PREAGGREGATED = "web_overview_preaggregated"
    WEB_STATS_PREAGGREGATED = "web_stats_preaggregated"
    WEB_STATS_PATHS_PREAGGREGATED = "web_stats_paths_preaggregated"
    WEB_VITALS_PATHS_PREAGGREGATED = "web_vitals_paths_preaggregated"
    WEB_STATS_FRUSTRATION_PREAGGREGATED = "web_stats_frustration_preaggregated"
    WEB_GOALS_PREAGGREGATED = "web_goals_preaggregated"
    SERIES_VALUES_PREAGGREGATED = "series_values_preaggregated"
    # Fixed-dimension tables driven by the scheduled web_dimensional_precompute
    # Dagster job (the precomputation-framework successor to v2 pre-aggregation).
    WEB_STATS_DIMENSIONAL_PREAGGREGATED = "web_stats_dimensional_preaggregated"
    WEB_BOUNCES_DIMENSIONAL_PREAGGREGATED = "web_bounces_dimensional_preaggregated"
    WEB_SESSIONS_DIMENSIONAL_PREAGGREGATED = "web_sessions_dimensional_preaggregated"
    # The same dimensional tables partitioned by the day of `period_bucket`, filled next to them for comparison.
    WEB_STATS_DIMENSIONAL_PREAGGREGATED_BY_DAY = "web_stats_dimensional_preaggregated_by_day"
    WEB_BOUNCES_DIMENSIONAL_PREAGGREGATED_BY_DAY = "web_bounces_dimensional_preaggregated_by_day"


# The HogQL table that reads each target table. The two dimensional web tables are read
# without HogQL, so they have no entry.
_READ_TABLES: dict[LazyComputationTable, Table] = {
    LazyComputationTable.PREAGGREGATION_RESULTS: PreaggregationResultsTable(),
    LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED: ExperimentExposuresPreaggregatedTable(),
    LazyComputationTable.EXPERIMENT_METRIC_EVENTS_PREAGGREGATED: ExperimentMetricEventsPreaggregatedTable(),
    LazyComputationTable.MARKETING_TOUCHPOINTS_PREAGGREGATED: MarketingTouchpointsPreaggregatedTable(),
    LazyComputationTable.MARKETING_CONVERSIONS_PREAGGREGATED: MarketingConversionsPreaggregatedTable(),
    LazyComputationTable.MARKETING_COSTS_PREAGGREGATED: MarketingCostsPreaggregatedTable(),
    LazyComputationTable.WEB_OVERVIEW_PREAGGREGATED: WebOverviewPreaggregatedTable(),
    LazyComputationTable.WEB_STATS_PREAGGREGATED: WebStatsPreaggregatedTable(),
    LazyComputationTable.WEB_STATS_PATHS_PREAGGREGATED: WebStatsPathsPreaggregatedTable(),
    LazyComputationTable.WEB_VITALS_PATHS_PREAGGREGATED: WebVitalsPathsPreaggregatedTable(),
    LazyComputationTable.WEB_STATS_FRUSTRATION_PREAGGREGATED: WebStatsFrustrationPreaggregatedTable(),
    LazyComputationTable.WEB_GOALS_PREAGGREGATED: WebGoalsPreaggregatedTable(),
    LazyComputationTable.SERIES_VALUES_PREAGGREGATED: SeriesValuesPreaggregatedTable(),
    LazyComputationTable.WEB_SESSIONS_DIMENSIONAL_PREAGGREGATED: WebSessionsPreaggregatedTable(),
}


def _read_table_load_balancing(table: LazyComputationTable) -> dict[str, str]:
    read_table = _READ_TABLES.get(table)
    if read_table is None or read_table.top_level_settings is None:
        return {}
    load_balancing = read_table.top_level_settings.load_balancing
    return {"load_balancing": load_balancing} if load_balancing is not None else {}


# Tables where expires_at is a Date (not DateTime64). Date truncates to midnight,
# so an expires_at just after midnight would round down to a time *before* the PG
# job expires. We add an extra day of buffer for these tables.
_DATE_EXPIRES_AT_TABLES: set[LazyComputationTable] = {
    LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
    LazyComputationTable.EXPERIMENT_METRIC_EVENTS_PREAGGREGATED,
    LazyComputationTable.MARKETING_TOUCHPOINTS_PREAGGREGATED,
    LazyComputationTable.MARKETING_CONVERSIONS_PREAGGREGATED,
    LazyComputationTable.MARKETING_COSTS_PREAGGREGATED,
}


# Tables built from data warehouse sources, not from events. Events retention does not apply to that data,
# so the executor must not clip or cap these jobs at the events-retention floor.
_EVENTS_RETENTION_EXEMPT_TABLES: frozenset[LazyComputationTable] = frozenset(
    {LazyComputationTable.MARKETING_COSTS_PREAGGREGATED}
)


# Tables whose rows outlive their job by less than EXPIRY_BUFFER_SECONDS. Their rows expire one by one through TTL
# merges, so superseded generations go away soon after their job expires. The buffer must stay above the longest read
# grace (`stale_while_revalidate_seconds`) a reader of the table passes, plus the longest query.
_SHORT_EXPIRY_BUFFER_SECONDS: dict[LazyComputationTable, int] = {
    LazyComputationTable.WEB_STATS_DIMENSIONAL_PREAGGREGATED_BY_DAY: 2 * 60 * 60,
    LazyComputationTable.WEB_BOUNCES_DIMENSIONAL_PREAGGREGATED_BY_DAY: 2 * 60 * 60,
}


def expiry_buffer_seconds(table: LazyComputationTable) -> int:
    """How long the ClickHouse rows of a job of `table` outlive the job."""
    return _SHORT_EXPIRY_BUFFER_SECONDS.get(table, EXPIRY_BUFFER_SECONDS)


def _get_ch_expires_at(job: "PreaggregationJob", table: LazyComputationTable) -> datetime:
    """Compute the ClickHouse expires_at for a job, accounting for the table's column type."""
    assert job.expires_at is not None
    extra_days = 1 if table in _DATE_EXPIRES_AT_TABLES else 0
    return job.expires_at + timedelta(seconds=expiry_buffer_seconds(table), days=extra_days)


@dataclass(frozen=False)
class LazyComputationQuery:
    """Normalized query information for lazy computation matching."""

    query: ast.SelectQuery
    table: LazyComputationTable
    timezone: str = "UTC"
    breakdown_fields: list[str] = field(default_factory=list)
    cache_key_context: dict[str, str] | None = None
    # The modifiers of the query that made the job, so an inline build prints against the events table the
    # identity names rather than the one the building request's own switches would pick.
    modifiers: HogQLQueryModifiers | None = None


@frozen
class ServedWindow:
    start: datetime
    end: datetime
    computed_at: datetime | None


@dataclass(frozen=True)
class LazyComputationResult:
    """Result of executing lazy computation jobs."""

    ready: bool
    job_ids: list[uuid.UUID]
    errors: list[str] = field(default_factory=list)
    # True if any insert failed with ClickHouse MEMORY_LIMIT_EXCEEDED. Lets callers react
    # to an OOM (e.g. cap a high-cardinality team's future inserts) without parsing errors.
    memory_exceeded: bool = False
    # True if any insert was refused with ClickHouse TOO_MANY_SIMULTANEOUS_QUERIES. Nothing was
    # written, so a caller can retry later instead of reading the uncached range directly.
    capacity_rejected: bool = False
    # True when the returned job_ids include recently-expired jobs served under the
    # executor's serve-stale grace instead of recomputing inline. The data is complete
    # but up to (TTL + grace) old; the caller decides whether to surface that.
    stale: bool = False
    # True when part of the coverage landed during this call (built inline, or waited on
    # another executor's build). Callers that skipped the replica quorum
    # (read_after_write=False) must not read these jobs in the same request: the parts
    # may not have replicated to the read replica yet, and a wrong result read now would
    # be cached. Serving live once and letting the next request use the jobs is the
    # intended reaction.
    freshly_built: bool = False
    # Oldest `computed_at` across the served jobs — the moment the stalest window in the
    # range was last materialized. None when nothing was served (not ready) or a served
    # job predates the column.
    computed_at: datetime | None = None
    # Every served job's range and computed_at, so a caller can ask how fresh a specific part of the
    # range is (for example the latest day) instead of only the oldest stamp.
    served_windows: tuple[ServedWindow, ...] = ()
    wait_timed_out: bool = False
    # True if an INSERT failed with ClickHouse TIMEOUT_EXCEEDED. With an `insert_deadline` that is the caller's
    # time running out, so a caller can tell it apart from a build that failed.
    insert_timed_out: bool = False


def _served_windows(jobs: list[PreaggregationJob]) -> tuple[ServedWindow, ...]:
    return tuple(ServedWindow(start=j.time_range_start, end=j.time_range_end, computed_at=j.computed_at) for j in jobs)


def _oldest_computed_at(jobs: list[PreaggregationJob]) -> datetime | None:
    """Oldest `computed_at` among served jobs — the stalest window bounds how old the data can be."""
    stamps = [j.computed_at for j in jobs if j.computed_at is not None]
    return min(stamps) if stamps else None


def events_table_cache_key_context(
    team: Team, modifiers: HogQLQueryModifiers | None, cache_key_context: dict[str, str] | None
) -> dict[str, str] | None:
    """The job identity context with the events table the build reads, when it is not the legacy one.

    The hashed AST names the `events` table whichever ClickHouse table it prints to, so without this a build from
    events_json would be served to readers of the legacy table and the other way round.
    """
    if not use_new_events_schema(team.pk, modifiers):
        return cache_key_context
    return {**(cache_key_context or {}), "events_table": "events_json"}


def compute_query_hash(query_info: LazyComputationQuery) -> str:
    """
    Compute a stable hash for a LazyComputationQuery object.
    The hash is based on the normalized query structure and timezone.
    """
    # Use repr() to get a deterministic string representation of the AST
    query_str = repr(query_info.query)

    # Include timezone and breakdown fields in the hash
    # Timezone matters because toStartOfDay uses the team timezone
    payload: dict[str, object] = {
        "query": query_str,
        "timezone": query_info.timezone,
        "breakdown_fields": sorted(query_info.breakdown_fields),
    }
    # Omit absent context so callers with unchanged semantics can reuse existing jobs.
    if query_info.cache_key_context:
        payload["cache_key_context"] = query_info.cache_key_context
    hash_input = json.dumps(payload, sort_keys=True)

    return hashlib.sha256(hash_input.encode()).hexdigest()


def get_daily_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """
    Generate daily time windows between start and end.
    Each window is [day_start, day_start + 1 day).
    """
    windows = []

    # Windows are UTC days, so a team-local bound must become UTC before its date is taken. Otherwise the
    # edge hours of a local day fall into UTC windows that are never built or served.
    if start.tzinfo is not None:
        start = start.astimezone(UTC)
    if end.tzinfo is not None:
        end = end.astimezone(UTC)

    # Normalize to start of day in UTC
    current = datetime(start.year, start.month, start.day, tzinfo=UTC)
    end_normalized = datetime(end.year, end.month, end.day, tzinfo=UTC)

    # If end has non-zero time (e.g., 23:59:59), include that day's window
    # For example: end=2025-01-02 23:59:59 should include the Jan 2 window
    if end.hour > 0 or end.minute > 0 or end.second > 0 or end.microsecond > 0:
        end_normalized = end_normalized + timedelta(days=1)

    while current < end_normalized:
        window_end = current + timedelta(days=1)
        windows.append((current, window_end))
        current = window_end

    return windows


def find_existing_jobs(
    team: Team,
    query_hash: str,
    start: datetime,
    end: datetime,
    expired_grace_seconds: float = 0,
) -> list[PreaggregationJob]:
    """
    Find all existing lazy computation jobs for the given team and query hash
    that overlap with the requested time range.

    Excludes expired jobs. ClickHouse data outlives the PG job by
    EXPIRY_BUFFER_SECONDS, so queries in flight when a job expires still
    find data. `expired_grace_seconds` relaxes the expiry cutoff to also return
    recently-expired jobs (for serve-stale reads); it must stay well under
    EXPIRY_BUFFER_SECONDS or the PG row may outlive its ClickHouse data.
    """
    min_expires_at = django_timezone.now() - timedelta(seconds=expired_grace_seconds)

    return list(
        PreaggregationJob.objects.filter(
            team=team,
            query_hash=query_hash,
            time_range_start__lt=end,
            time_range_end__gt=start,
            status__in=[PreaggregationJob.Status.READY, PreaggregationJob.Status.PENDING],
        )
        .filter(
            # Only include jobs with expires_at far enough in the future.
            # Jobs with expires_at=NULL (legacy) are intentionally excluded.
            Q(expires_at__gte=min_expires_at)
        )
        .order_by("time_range_start")
    )


def _intervals_overlap(start1: datetime, end1: datetime, start2: datetime, end2: datetime) -> bool:
    """Check if two half-open intervals [start1, end1) and [start2, end2) overlap."""
    return start1 < end2 and start2 < end1


def filter_overlapping_jobs(jobs: list[PreaggregationJob]) -> list[PreaggregationJob]:
    """
    Filter out overlapping jobs, keeping only the most recently created one in case of conflict.

    When multiple jobs have overlapping time ranges, we prefer the one with the most recent
    created_at timestamp. This ensures we use the freshest data when there are duplicates.

    Uses a greedy algorithm: sort by creation date descending, then include each job only
    if it doesn't overlap with any already-selected job.
    """
    if len(jobs) <= 1:
        return jobs

    # Sort by created_at descending (most recent first)
    sorted_jobs = sorted(jobs, key=lambda j: j.created_at, reverse=True)

    selected: list[PreaggregationJob] = []
    for job in sorted_jobs:
        if not any(
            _intervals_overlap(
                job.time_range_start,
                job.time_range_end,
                selected_job.time_range_start,
                selected_job.time_range_end,
            )
            for selected_job in selected
        ):
            selected.append(job)

    return selected


def _serve_set(fresh_jobs: list[PreaggregationJob]) -> list[PreaggregationJob]:
    """The READY jobs a read serves. PENDING jobs are dropped before the overlap filter, so a newer
    PENDING job cannot hide an older READY job that still holds the data."""
    return filter_overlapping_jobs([j for j in fresh_jobs if j.status == PreaggregationJob.Status.READY])


def find_missing_contiguous_windows(
    existing_jobs: list[PreaggregationJob],
    start_timestamp: datetime,
    end_timestamp: datetime,
) -> list[tuple[datetime, datetime]]:
    """
    Find which daily windows are not covered by existing READY or PENDING jobs,
    then merge contiguous missing windows into ranges.

    For example, if the range is Jan 1-4 and a job exists for Jan 2,
    this returns: [(Jan 1, Jan 2), (Jan 3, Jan 4)]

    If no jobs exist for Jan 1-4, it returns: [(Jan 1, Jan 4)]
    """
    # Some callers pass naive datetimes; window bounds and job rows are aware UTC.
    if end_timestamp.tzinfo is None:
        end_timestamp = end_timestamp.replace(tzinfo=UTC)

    # Step 1: Generate daily windows for the range
    daily_windows = get_daily_windows(start_timestamp, end_timestamp)

    # Step 2: Find missing daily windows
    missing = []
    for window_start, window_end in daily_windows:
        # The final window is rounded up to a full day, but the query reads only
        # up to end_timestamp. A claim clamped to the data horizon (see
        # clamp_ranges_to_data_horizon) must count as covering, or every read at
        # the same `end` would rebuild the same window.
        required_end = min(window_end, end_timestamp)
        # Check if this window is covered by any READY or PENDING job
        is_covered = False
        for job in existing_jobs:
            if (
                job.status in (PreaggregationJob.Status.READY, PreaggregationJob.Status.PENDING)
                and job.time_range_start <= window_start
                and job.time_range_end >= required_end
            ):
                is_covered = True
                break
        if not is_covered:
            missing.append((window_start, window_end))

    # Step 3: Merge contiguous windows into ranges
    if not missing:
        return []

    # Sort by start time (should already be sorted, but be safe)
    sorted_windows = sorted(missing, key=lambda w: w[0])

    merged = []
    current_start, current_end = sorted_windows[0]

    for window_start, window_end in sorted_windows[1:]:
        # If this window is contiguous with the current range, extend it
        if window_start == current_end:
            current_end = window_end
        else:
            # Not contiguous, save the current range and start a new one
            merged.append((current_start, current_end))
            current_start, current_end = window_start, window_end

    # Don't forget to add the last range
    merged.append((current_start, current_end))

    return merged


@frozen
class BuildRange:
    """One contiguous span a single job's INSERT fills, with its band TTL."""

    start: datetime
    end: datetime
    ttl_seconds: int


@frozen
class LazyComputationPlan:
    """What `execute()` would do for a range at this moment, read from Postgres only.

    When `servable_stale` is True, `execute()` serves `ready_job_ids` stale, so `build_ranges`
    and `pending_job_ids` are empty. The plan is a snapshot: another executor can create or
    finish jobs before a later `execute()` runs.
    """

    ready_job_ids: tuple[uuid.UUID, ...]
    pending_job_ids: tuple[uuid.UUID, ...]
    build_ranges: tuple[BuildRange, ...]
    servable_stale: bool


@frozen
class _Coverage:
    fresh_jobs: list[PreaggregationJob]
    pending_jobs: list[PreaggregationJob]
    build_ranges: list[BuildRange]
    # The READY jobs that `execute()` serves under the stale grace, or None when it does not serve stale.
    stale_cover: list[PreaggregationJob] | None


def _historical_end(end: datetime, end_is_data_horizon: bool, now_utc: datetime) -> datetime | None:
    """`end` when it is a data horizon on a past UTC day, so that build ranges are clamped to it.

    A truncated build must not mark unstored hours as covered. Some callers pass a naive `end`;
    treat it as UTC like the window math does.
    """
    today_start_utc = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=UTC)
    end_utc = end if end.tzinfo is not None else end.replace(tzinfo=UTC)
    return end_utc if end_is_data_horizon and end_utc < today_start_utc else None


def clamp_ranges_to_data_horizon(
    ttl_ranges: list[tuple[datetime, datetime, int]],
    horizon: datetime | None,
) -> list[BuildRange]:
    """
    Clamp build ranges so no created job claims time past `horizon`, the point
    up to which the INSERT stores data. A None horizon only wraps the ranges.

    Daily windows round the final day up to midnight, so a historical mid-day
    horizon would otherwise create a job that claims hours it never stored, and
    every later read would treat the unstored tail as covered until the job
    expires (up to 60 days in the frozen band).

    A range that crosses the horizon splits at the horizon's day boundary: the
    complete days keep a full-day claim and the partial tail becomes its own
    job. Split jobs tile, so a later full-day rebuild replaces only the tail.
    A single clamped multi-day job would partially overlap that rebuild and be
    evicted whole by `filter_overlapping_jobs`, dropping its complete days.

    Callers must not pass a horizon on the current UTC day: the same-day TTL
    already refreshes today's window, and a clamped claim would force a
    rebuild on every read.
    """
    if horizon is None:
        return [BuildRange(start=s, end=e, ttl_seconds=ttl) for s, e, ttl in ttl_ranges]

    clamped: list[BuildRange] = []
    horizon_day_start = datetime(horizon.year, horizon.month, horizon.day, tzinfo=UTC)
    for range_start, range_end, ttl in ttl_ranges:
        if range_end <= horizon:
            clamped.append(BuildRange(start=range_start, end=range_end, ttl_seconds=ttl))
            continue
        split = max(range_start, horizon_day_start)
        if split > range_start:
            clamped.append(BuildRange(start=range_start, end=split, ttl_seconds=ttl))
        if horizon > split:
            clamped.append(BuildRange(start=split, end=horizon, ttl_seconds=ttl))
    return clamped


def create_lazy_computation_job(
    team: Team,
    query_hash: str,
    time_range_start: datetime,
    time_range_end: datetime,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    expires_at_cap: datetime | None = None,
) -> PreaggregationJob | None:
    """Create a new PENDING job with expiry time, or return None when another
    PENDING row already holds the `unique_pending_job_per_range` slot.

    `expires_at_cap` is a ceiling on the TTL expiry. It must apply here, before the
    INSERT, because the ClickHouse rows take their expires_at from the job.

    Uses INSERT .. ON CONFLICT DO NOTHING (`ignore_conflicts`) so losing the
    race is a silent no-op rather than a logged Postgres error with a rolled-back
    transaction; executors race on these windows by design. Only unique
    conflicts are suppressed: FK and check-constraint violations still raise
    IntegrityError to the caller.
    """
    expires_at = django_timezone.now() + timedelta(seconds=ttl_seconds)
    if expires_at_cap is not None:
        expires_at = min(expires_at, expires_at_cap)
    job = PreaggregationJob(
        team=team,
        query_hash=query_hash,
        time_range_start=time_range_start,
        time_range_end=time_range_end,
        status=PreaggregationJob.Status.PENDING,
        expires_at=expires_at,
    )
    # ignore_conflicts emits a bare ON CONFLICT DO NOTHING, which relies on the
    # partial unique index being the only realistic unique conflict on this
    # table; a future unique constraint would have its violations misreported
    # as lost races.
    PreaggregationJob.objects.bulk_create([job], ignore_conflicts=True)
    # ignore_conflicts suppresses RETURNING and the UUID pk is generated
    # client-side, so probe by pk to learn whether the row actually landed.
    # Pinned to the writer: a replica-routed read here would misclassify the
    # winner as a loser and orphan its own PENDING row.
    if not PreaggregationJob.objects.using(DEFAULT_DB_ALIAS).filter(id=job.id).exists():
        return None
    return job


def build_lazy_computation_insert_sql(
    team: Team,
    job_id: str,
    select_query: ast.SelectQuery,
    time_range_start: datetime,
    time_range_end: datetime,
    expires_at: datetime,
    modifiers: HogQLQueryModifiers | None = None,
) -> tuple[str, dict]:
    """
    Build the INSERT ... SELECT SQL for populating lazy-computed results.

    Takes a SelectQuery AST with 3 expressions (time_window_start, breakdown_value, uniq_exact_state)
    and prepends team_id and appends job_id and expires_at, then adds a date range filter to the WHERE clause.
    Returns the full SQL string ready to execute.
    """
    # Deep copy the query to avoid mutating the original
    query = copy.deepcopy(select_query)

    # Validate the query has the expected structure
    assert query.select is not None, "SelectQuery must have select expressions"
    assert len(query.select) == 3, f"SelectQuery must have exactly 3 expressions, got {len(query.select)}"

    # Prepend team_id as a constant (since we filter by team_id, it's always the same)
    team_id_expr = ast.Alias(alias="team_id", expr=ast.Constant(value=team.id))
    query.select.insert(0, team_id_expr)

    # Append job_id
    job_id_expr = ast.Alias(
        alias="job_id",
        expr=ast.Call(name="toUUID", args=[ast.Constant(value=job_id)]),
    )
    query.select.append(job_id_expr)

    # Append expires_at
    expires_at_expr = ast.Alias(
        alias="expires_at",
        expr=ast.Constant(value=expires_at),
    )
    query.select.append(expires_at_expr)

    # Build the date range filter
    date_range_filter = ast.And(
        exprs=[
            ast.CompareOperation(
                op=ast.CompareOperationOp.GtEq,
                left=ast.Field(chain=["timestamp"]),
                right=ast.Constant(value=time_range_start),
            ),
            ast.CompareOperation(
                op=ast.CompareOperationOp.Lt,
                left=ast.Field(chain=["timestamp"]),
                right=ast.Constant(value=time_range_end),
            ),
        ]
    )

    # Add date range filter to existing WHERE clause
    if query.where is not None:
        query.where = ast.And(exprs=[query.where, date_range_filter])
    else:
        query.where = date_range_filter

    # Print the SELECT query to ClickHouse SQL
    context = HogQLContext(
        team_id=team.id,
        team=team,
        enable_select_queries=True,
        limit_top_select=False,
        modifiers=modifiers if modifiers is not None else HogQLQueryModifiers(),
    )
    select_sql, _ = prepare_and_print_ast(
        query,
        context=context,
        dialect="clickhouse",
    )

    sql = f"""INSERT INTO {DISTRIBUTED_PREAGGREGATION_RESULTS_TABLE()} (
    team_id,
    time_window_start,
    breakdown_value,
    uniq_exact_state,
    job_id,
    expires_at
)
{select_sql}"""

    return sql, context.values


def _written_rows(insert_result: object) -> int:
    """How many rows an INSERT wrote, or 0.

    `sync_execute` swaps an INSERT's result for the ClickHouse `written_rows` progress counter,
    but only when that counter is nonzero — otherwise it passes the driver's (empty) result
    through. So "not an int" is precisely the zero-row case.
    """
    return insert_result if isinstance(insert_result, int) else 0


def run_lazy_computation_insert(
    team: Team,
    job: PreaggregationJob,
    query_info: LazyComputationQuery,
) -> int:
    """Run the INSERT query to populate lazy-computed results in ClickHouse.

    Returns the number of rows written, which the executor uses to tell a genuinely computed
    window from an empty one.
    """
    ch_expires_at = _get_ch_expires_at(job, LazyComputationTable.PREAGGREGATION_RESULTS)

    insert_sql, values = build_lazy_computation_insert_sql(
        team=team,
        job_id=str(job.id),
        select_query=query_info.query,
        time_range_start=job.time_range_start,
        time_range_end=job.time_range_end,
        expires_at=ch_expires_at,
        modifiers=query_info.modifiers,
    )

    set_ch_query_started(job.id)
    with tags_context(
        client_query_id=str(job.id),
        team_id=team.id,
        precompute_window_start=str(job.time_range_start),
        precompute_window_end=str(job.time_range_end),
    ):
        return _written_rows(
            sync_execute(
                insert_sql,
                values,
                settings=_get_insert_settings(team.id, query_info.table, modifiers=query_info.modifiers),
            )
        )


class LazyComputationExecutor:
    """
    Executes computation jobs with configurable waiting behavior.

    When a PENDING job already exists for a requested range, the executor always
    waits for it rather than creating a duplicate. This is enforced by a partial
    unique index that prevents multiple PENDING jobs for the same range.

    Uses Redis pubsub for instant job completion notifications (no PG polling).
    Stale detection checks ClickHouse query liveness via poll_query_performance heartbeats.

    Settings can be configured at initialization:
    - wait_timeout_seconds: Max time to wait for pending jobs (default 180s)
    - poll_interval_seconds: Initial poll interval, doubles each iteration (default 1s)
    - max_poll_interval_seconds: Cap for exponential backoff (default 30s)
    - max_retries: Max retries for failed jobs (default 1, meaning 2 total attempts)
    - ttl_schedule: TtlSchedule controlling how long lazy-computed data persists per time range
    - stale_pending_threshold_seconds: How long before a PENDING job is considered stale
    - ch_start_grace_period_seconds: Grace period before declaring "not started" as stale
    - stale_while_revalidate_seconds: When set, a request that would otherwise compute inline
      (or block on another executor's pending jobs) is served from READY jobs that expired
      within the last N seconds — complete-but-stale data, returned immediately with
      `stale=True`. Must stay well under EXPIRY_BUFFER_SECONDS (48h) so the underlying
      ClickHouse rows are guaranteed to still exist.
    - events_retention_months: The team's enforced events retention, or None. When set, a
      range that starts before `retention_build_floor` is a miss, and each new job's
      expires_at is capped with `retention_expires_at_cap`, so no precomputed row outlives
      the events it was built from.
    """

    def __init__(
        self,
        wait_timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        max_poll_interval_seconds: float = DEFAULT_MAX_POLL_INTERVAL_SECONDS,
        max_retries: int = DEFAULT_RETRIES,
        ttl_schedule: TtlSchedule = DEFAULT_TTL_SCHEDULE,
        stale_pending_threshold_seconds: float = DEFAULT_STALE_PENDING_THRESHOLD_SECONDS,
        ch_start_grace_period_seconds: float = DEFAULT_CH_START_GRACE_PERIOD_SECONDS,
        stale_while_revalidate_seconds: float | None = None,
        run_inserts: bool = True,
        events_retention_months: int | None = None,
    ) -> None:
        if stale_while_revalidate_seconds is not None and stale_while_revalidate_seconds >= EXPIRY_BUFFER_SECONDS:
            raise ValueError("stale_while_revalidate_seconds must be below EXPIRY_BUFFER_SECONDS")
        self.wait_timeout_seconds = wait_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.max_poll_interval_seconds = max_poll_interval_seconds
        self.max_retries = max_retries
        self.ttl_schedule = ttl_schedule
        self.stale_pending_threshold_seconds = stale_pending_threshold_seconds
        self.ch_start_grace_period_seconds = ch_start_grace_period_seconds
        self.stale_while_revalidate_seconds = stale_while_revalidate_seconds
        # Check-only mode: never create jobs or wait on pending ones. A request
        # either gets served from covering READY jobs (fresh, or stale within the
        # revalidate grace) or is told `ready=False` immediately so it can fall
        # back to a live query while something else computes in the background.
        self.run_inserts = run_inserts
        self.events_retention_months = events_retention_months

    def plan(
        self,
        team: Team,
        query_info: LazyComputationQuery,
        start: datetime,
        end: datetime,
        end_is_data_horizon: bool = False,
    ) -> LazyComputationPlan | None:
        """Report what `execute()` would serve, wait on and build for this range, without doing it.

        Reads Postgres only: it creates no job, takes no lock and runs no ClickHouse query, so a
        caller can size a build before it picks where to run it. Returns None when the range
        starts before the events-retention floor, where `execute()` misses without a build.
        """
        now_utc = django_timezone.now()
        if self._reaches_retention_floor(start, now_utc):
            return None
        coverage = self._read_coverage(
            team,
            compute_query_hash(query_info),
            start,
            end,
            _historical_end(end, end_is_data_horizon, now_utc),
        )
        if coverage.stale_cover is not None:
            return LazyComputationPlan(
                ready_job_ids=tuple(j.id for j in coverage.stale_cover),
                pending_job_ids=(),
                build_ranges=(),
                servable_stale=True,
            )
        return LazyComputationPlan(
            ready_job_ids=tuple(j.id for j in _serve_set(coverage.fresh_jobs)),
            pending_job_ids=tuple(j.id for j in coverage.pending_jobs),
            build_ranges=tuple(coverage.build_ranges),
            servable_stale=False,
        )

    def execute(
        self,
        team: Team,
        query_info: LazyComputationQuery,
        start: datetime,
        end: datetime,
        run_insert: Callable[[Team, PreaggregationJob], int | None] | None = None,
        end_is_data_horizon: bool = False,
    ) -> LazyComputationResult:
        """
        Execute computation jobs for the given query and time range.

        Runs a loop that inserts missing ranges first (doing useful work), then
        waits for any pending jobs created by other executors. The loop repeats
        until all ranges are covered or an error/timeout occurs.

        Returns ready=True with job_ids on success, or ready=False on any failure.
        Never returns partial results — either all ranges are covered or none.

        Args:
            run_insert: Optional custom insert function. If not provided, uses the
                        default AST-based run_computation_insert with query_info. Returns the
                        number of rows it wrote, or None when it can't report one — see the
                        empty-insert branch below for what a 0 buys.
            end_is_data_horizon: True when the caller's INSERT stores no rows past
                        `end` (it bakes `end` into its own filters), so the final
                        day's job must not claim past it. Leave False when the
                        INSERT fills whole daily windows regardless of `end`,
                        because clamping those would create a new partial-tail job
                        for every distinct `end` a user submits.
        """
        insert_fn = run_insert or (lambda t, j: run_lazy_computation_insert(t, j, query_info))
        query_hash = compute_query_hash(query_info)

        errors: list[str] = []
        failures = 0
        memory_exceeded = False
        capacity_rejected = False
        start_time = time.monotonic()
        interval = self.poll_interval_seconds
        subscribed_ids: set[uuid.UUID] = set()
        pubsub: redis_lib.client.PubSub | None = None
        jobs_created = 0
        waited_job_ids: set[uuid.UUID] = set()
        conflict_passes = 0

        had_ready_at_start: bool | None = None

        now_utc = django_timezone.now()
        historical_end = _historical_end(end, end_is_data_horizon, now_utc)
        reaches_retention_floor = self._reaches_retention_floor(start, now_utc)

        def _log_execution(outcome: str, result: LazyComputationResult) -> None:
            if outcome in ("check_miss", "retention_floor_miss", "retention_cap_expired"):
                # These misses return before any job is created or waited on,
                # which the branch below would misread as a cache hit.
                cache_state = "partial_hit" if had_ready_at_start else "miss"
            elif jobs_created == 0 and not waited_job_ids:
                cache_state = "hit"
            elif had_ready_at_start:
                cache_state = "partial_hit"
            else:
                cache_state = "miss"
            LAZY_COMPUTATION_EXECUTIONS_TOTAL.labels(
                outcome=outcome,
                cache_state=cache_state,
                table=str(query_info.table),
            ).inc()
            logger.info(
                "lazy_computation.executed",
                query_hash=query_hash,
                table=str(query_info.table),
                outcome=outcome,
                cache_state=cache_state,
                total_duration_ms=round((time.monotonic() - start_time) * 1000),
                jobs_created=jobs_created,
                jobs_waited_for=len(waited_job_ids),
                time_range_start=str(start),
                time_range_end=str(end),
                time_range_days=(end - start).days,
            )

        if reaches_retention_floor:
            # Windows before the floor cannot be built, and clipping the range would report partial
            # coverage as ready. Readers that checked the floor earlier can still land here when the
            # floor advanced in between, so a miss sends every such range to the live query.
            result = LazyComputationResult(ready=False, job_ids=[])
            _log_execution("retention_floor_miss", result)
            return result

        try:
            while True:
                if time.monotonic() - start_time >= self.wait_timeout_seconds:
                    errors.append("Timeout waiting for computation jobs")
                    result = LazyComputationResult(
                        wait_timed_out=True,
                        ready=False,
                        job_ids=[],
                        errors=errors,
                        memory_exceeded=memory_exceeded,
                        capacity_rejected=capacity_rejected,
                    )
                    _log_execution("timeout", result)
                    return result

                coverage = self._read_coverage(team, query_hash, start, end, historical_end)
                pending_jobs = coverage.pending_jobs
                build_ranges = coverage.build_ranges

                if had_ready_at_start is None:
                    had_ready_at_start = any(j.status == PreaggregationJob.Status.READY for j in coverage.fresh_jobs)

                if coverage.stale_cover is not None:
                    result = LazyComputationResult(
                        ready=True,
                        job_ids=[j.id for j in coverage.stale_cover],
                        stale=True,
                        computed_at=_oldest_computed_at(coverage.stale_cover),
                        served_windows=_served_windows(coverage.stale_cover),
                    )
                    _log_execution("stale_hit", result)
                    return result

                # Check-only mode: the range isn't fully covered by servable READY
                # jobs (the stale-serve above would have returned), and this request
                # must not compute inline or block on someone else's pending job —
                # report the miss so the caller serves live and warms in background.
                if not self.run_inserts and (build_ranges or pending_jobs):
                    result = LazyComputationResult(
                        ready=False,
                        job_ids=[],
                        errors=errors,
                        memory_exceeded=memory_exceeded,
                        capacity_rejected=capacity_rejected,
                    )
                    _log_execution("check_miss", result)
                    return result

                # Step 3: Insert missing ranges
                did_work = False
                lost_create_race = False
                if build_ranges and failures <= self.max_retries:
                    for build_range in build_ranges:
                        # Each insert runs inline and is bounded only by the ClickHouse
                        # max_execution_time, which is larger than our wait budget. A capped
                        # (narrow) window can produce many ranges; stop before starting another
                        # insert once the budget is spent rather than running the whole set
                        # back-to-back and blowing well past wait_timeout_seconds.
                        if time.monotonic() - start_time >= self.wait_timeout_seconds:
                            errors.append("Timeout waiting for computation jobs")
                            result = LazyComputationResult(
                                wait_timed_out=True,
                                ready=False,
                                job_ids=[],
                                errors=errors,
                                memory_exceeded=memory_exceeded,
                                capacity_rejected=capacity_rejected,
                            )
                            _log_execution("timeout", result)
                            return result

                        expires_at_cap = (
                            retention_expires_at_cap(build_range.start, self.events_retention_months)
                            if self.events_retention_months is not None
                            else None
                        )
                        if expires_at_cap is not None and expires_at_cap <= django_timezone.now():
                            # The floor advanced while this call ran. A job created now would expire at
                            # once, and `find_existing_jobs` would drop it on the next pass, so the loop
                            # would rebuild the same window until the wait budget runs out.
                            result = LazyComputationResult(
                                ready=False,
                                job_ids=[],
                                errors=errors,
                                memory_exceeded=memory_exceeded,
                                capacity_rejected=capacity_rejected,
                            )
                            _log_execution("retention_cap_expired", result)
                            return result

                        # `ttl_seconds` is the band TTL used for merging; the job's real expiry adds the jitter
                        new_job = create_lazy_computation_job(
                            team,
                            query_hash,
                            build_range.start,
                            build_range.end,
                            self.ttl_schedule.get_ttl(build_range.start, jittered=True),
                            expires_at_cap=expires_at_cap,
                        )
                        if new_job is None:
                            # Another executor created a PENDING job for this range; the
                            # rescan at the top of the loop will pick it up. The log keeps
                            # the per-window trace that Postgres logs no longer carry, so
                            # investigations can still identify which windows are colliding.
                            LAZY_COMPUTATION_JOB_CREATE_CONFLICTS_TOTAL.labels(table=str(query_info.table)).inc()
                            logger.info(
                                "lazy_computation.job_create_conflict",
                                team_id=team.id,
                                query_hash=query_hash,
                                table=str(query_info.table),
                                time_range_start=str(build_range.start),
                                time_range_end=str(build_range.end),
                            )
                            if self._try_fail_expired_pending_job(team, query_hash, build_range.start, build_range.end):
                                LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(
                                    outcome="expired", table=str(query_info.table)
                                ).inc()
                                logger.warning(
                                    "lazy_computation.expired_pending_job_failed",
                                    team_id=team.id,
                                    query_hash=query_hash,
                                    table=str(query_info.table),
                                    time_range_start=str(build_range.start),
                                    time_range_end=str(build_range.end),
                                )
                            lost_create_race = True
                            continue

                        # `had_ready_at_start` is set above before the create loop runs and
                        # is the same signal `_log_execution` uses to compute the executor's
                        # final cache_state. Reusing it here keeps job-level and
                        # execution-level series aligned. Hits never enter this branch.
                        LAZY_COMPUTATION_JOBS_CREATED_TOTAL.labels(
                            cache_state="partial_hit" if had_ready_at_start else "miss",
                            table=str(query_info.table),
                        ).inc()

                        try:
                            insert_start = time.monotonic()
                            rows_written = insert_fn(team, new_job)
                            insert_elapsed = time.monotonic() - insert_start
                            # An empty window is only provisionally computed — see
                            # `TtlSchedule.empty_result_ttl_seconds` for why, and note this only
                            # applies to callers that opted in. `rows_written is None` means the
                            # insert function can't report a count, which is not a claim of
                            # emptiness. `min` because the cap is a ceiling, never a floor: a short
                            # band (today's window) already comes back sooner than the cap.
                            wrote_nothing = rows_written == 0
                            new_job.status = PreaggregationJob.Status.READY
                            new_job.computed_at = django_timezone.now()
                            if wrote_nothing and new_job.expires_at is not None:
                                empty_expires_at = self.ttl_schedule.empty_result_expires_at(
                                    new_job.computed_at, build_range.end
                                )
                                if empty_expires_at is not None:
                                    new_job.expires_at = min(new_job.expires_at, empty_expires_at)
                            new_job.save()
                            publish_job_completion(new_job.id, "ready")
                            LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(
                                outcome="ready_empty" if wrote_nothing else "ready",
                                table=str(query_info.table),
                            ).inc()
                            jobs_created += 1
                            logger.info(
                                "lazy_computation.job_completed",
                                job_id=str(new_job.id),
                                query_hash=query_hash,
                                table=str(query_info.table),
                                time_range_start=str(build_range.start),
                                time_range_end=str(build_range.end),
                                ttl_seconds=build_range.ttl_seconds,
                                insert_duration_ms=round(insert_elapsed * 1000),
                                rows_written=rows_written,
                                expires_at=str(new_job.expires_at),
                            )
                        except Exception as e:
                            insert_elapsed = time.monotonic() - insert_start
                            memory_exceeded = memory_exceeded or is_memory_limit_error(e)
                            capacity_rejected = capacity_rejected or is_capacity_rejected_error(e)
                            new_job.status = PreaggregationJob.Status.FAILED
                            new_job.error = str(e)
                            new_job.save()
                            publish_job_completion(new_job.id, "failed")
                            LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(
                                outcome="failed", table=str(query_info.table)
                            ).inc()
                            jobs_created += 1
                            logger.warning(
                                "lazy_computation.job_failed",
                                job_id=str(new_job.id),
                                query_hash=query_hash,
                                table=str(query_info.table),
                                time_range_start=str(build_range.start),
                                time_range_end=str(build_range.end),
                                ttl_seconds=build_range.ttl_seconds,
                                insert_duration_ms=round(insert_elapsed * 1000),
                                error=str(e)[:500],
                                error_type=type(e).__name__,
                                is_retryable=not is_non_retryable_error(e),
                                failure_number=failures + 1,
                            )
                            if isinstance(e, CancelledError):
                                raise
                            if is_non_retryable_error(e):
                                errors.append(str(e))
                                result = LazyComputationResult(
                                    ready=False,
                                    job_ids=[],
                                    errors=errors,
                                    memory_exceeded=memory_exceeded,
                                    capacity_rejected=capacity_rejected,
                                    insert_timed_out=is_timeout_error(e),
                                )
                                _log_execution("non_retryable_error", result)
                                return result
                            failures += 1
                            if failures > self.max_retries:
                                errors.append(f"Max retries ({self.max_retries}) exceeded: {e}")
                                result = LazyComputationResult(
                                    ready=False,
                                    job_ids=[],
                                    errors=errors,
                                    memory_exceeded=memory_exceeded,
                                    capacity_rejected=capacity_rejected,
                                )
                                _log_execution("max_retries_exceeded", result)
                                return result
                        did_work = True

                if build_ranges and failures > self.max_retries:
                    errors.append("Max retries exceeded for computation")
                    result = LazyComputationResult(
                        ready=False,
                        job_ids=[],
                        errors=errors,
                        memory_exceeded=memory_exceeded,
                        capacity_rejected=capacity_rejected,
                    )
                    _log_execution("max_retries_exceeded", result)
                    return result

                if did_work or lost_create_race:
                    if lost_create_race and not did_work:
                        # In the healthy race the loser's next rescan sees the winner's
                        # committed PENDING row and moves to the wait branch, so the
                        # first conflict pass retries immediately. An expired blocking
                        # row is failed by _try_fail_expired_pending_job above, so the
                        # next pass can recreate it. Conflicts that still repeat with
                        # the window missing would hot-spin no-op inserts until the
                        # wait budget runs out. Pace those retries with the same
                        # backoff the wait branch uses.
                        conflict_passes += 1
                        if conflict_passes > 1:
                            remaining = self.wait_timeout_seconds - (time.monotonic() - start_time)
                            if remaining > 0:
                                time.sleep(min(interval, remaining))
                            interval = min(interval * 2, self.max_poll_interval_seconds)
                    else:
                        conflict_passes = 0
                        interval = self.poll_interval_seconds
                    continue

                # Step 4: Wait for pending jobs
                if pending_jobs:
                    conflict_passes = 0
                    waited_job_ids.update(j.id for j in pending_jobs)

                    if pubsub is None:
                        pubsub = subscribe_to_jobs([j.id for j in pending_jobs])
                        subscribed_ids = {j.id for j in pending_jobs}
                    else:
                        for job in pending_jobs:
                            if job.id not in subscribed_ids:
                                pubsub.subscribe(job_channel(job.id))
                                subscribed_ids.add(job.id)

                    for job in pending_jobs:
                        if self._is_job_stale(job):
                            marked = self._try_mark_stale_job_as_failed(job)
                            if marked:
                                LAZY_COMPUTATION_JOBS_FINISHED_TOTAL.labels(
                                    outcome="stale", table=str(query_info.table)
                                ).inc()
                                logger.warning(
                                    "lazy_computation.job_marked_stale",
                                    job_id=str(job.id),
                                    query_hash=query_hash,
                                    table=str(query_info.table),
                                    job_age_seconds=round((django_timezone.now() - job.created_at).total_seconds()),
                                )

                    remaining = self.wait_timeout_seconds - (time.monotonic() - start_time)
                    wait_time = min(interval, remaining)
                    if wait_time > 0:
                        self._wait_for_notification(pubsub, wait_time)
                    interval = min(interval * 2, self.max_poll_interval_seconds)
                    continue

                # Step 5: Nothing to insert, nothing pending — done
                break
        finally:
            if pubsub:
                try:
                    pubsub.unsubscribe()
                    pubsub.close()
                except Exception:
                    pass

        # All ranges covered — collect READY job IDs
        final_jobs = find_existing_jobs(team, query_hash, start, end)
        final_fresh = self._filter_by_freshness(final_jobs)
        final_ready = _serve_set(final_fresh)
        result = LazyComputationResult(
            ready=True,
            job_ids=[j.id for j in final_ready],
            freshly_built=jobs_created > 0 or bool(waited_job_ids),
            computed_at=_oldest_computed_at(final_ready),
            served_windows=_served_windows(final_ready),
        )
        _log_execution("success", result)
        return result

    def _reaches_retention_floor(self, start: datetime, now_utc: datetime) -> bool:
        if self.events_retention_months is None:
            return False
        # Compare in UTC: daily windows take the calendar date of `start` as given, so a non-UTC
        # start would select a UTC window for its local date, which can sit before the floor.
        start_utc = start.astimezone(UTC) if start.tzinfo is not None else start.replace(tzinfo=UTC)
        return start_utc < retention_build_floor(self.events_retention_months, now_utc)

    def _read_coverage(
        self,
        team: Team,
        query_hash: str,
        start: datetime,
        end: datetime,
        historical_end: datetime | None,
    ) -> _Coverage:
        """Steps 1 to 2.5 of `execute()`. `plan()` calls it too, so both apply the same stale grace."""
        # Step 1: See what exists, filter out stale READY jobs
        existing_jobs = find_existing_jobs(team, query_hash, start, end)
        fresh_jobs = self._filter_by_freshness(existing_jobs)
        pending_jobs = [j for j in fresh_jobs if j.status == PreaggregationJob.Status.PENDING]

        # Step 2: Find missing ranges, split at TTL boundaries.
        # Coverage is checked on the overlap-filtered set because that is
        # the set the final return serves: the filter drops an older job
        # that a newer one overlaps, so a window only the older job covered
        # would read as zero if the unfiltered union counted it as covered.
        # The filter can also hide a window covered only by an older
        # PENDING job; recomputing it costs at most one duplicate build.
        missing_ranges = find_missing_contiguous_windows(filter_overlapping_jobs(fresh_jobs), start, end)
        build_ranges = clamp_ranges_to_data_horizon(
            split_ranges_by_ttl(missing_ranges, self.ttl_schedule), historical_end
        )

        # Step 2.5: Serve stale. If this request would otherwise compute inline or
        # block on another executor's pending jobs, and READY jobs within the grace
        # fully cover the range, return them immediately — complete-but-stale beats
        # blocking. Whoever refreshes (the warmer, or a request after the grace)
        # replaces the data; `filter_overlapping_jobs` always prefers newer jobs.
        stale_cover: list[PreaggregationJob] | None = None
        if self.stale_while_revalidate_seconds is not None and (build_ranges or pending_jobs):
            graced = find_existing_jobs(
                team, query_hash, start, end, expired_grace_seconds=self.stale_while_revalidate_seconds
            )
            graced_ready = self._filter_by_freshness(
                [j for j in graced if j.status == PreaggregationJob.Status.READY],
                grace_seconds=self.stale_while_revalidate_seconds,
            )
            # Coverage must be checked on the overlap-filtered set that will actually
            # be returned: the filter prefers newer jobs, so a newer narrow job can
            # evict an older broad one and reopen a gap the unfiltered set covered.
            covering = filter_overlapping_jobs(graced_ready)
            if not find_missing_contiguous_windows(covering, start, end):
                stale_cover = covering

        return _Coverage(
            fresh_jobs=fresh_jobs,
            pending_jobs=pending_jobs,
            build_ranges=build_ranges,
            stale_cover=stale_cover,
        )

    def _try_fail_expired_pending_job(
        self, team: Team, query_hash: str, range_start: datetime, range_end: datetime
    ) -> bool:
        """
        Mark an expired PENDING row as FAILED so its window can be recomputed.

        A PENDING row past its expires_at is excluded by find_existing_jobs but
        still holds the unique_pending_job_per_range slot, so its window shows as
        missing while every attempt to create a job for it hits a conflict. The
        wait branch never stale-marks such a row because it only sees jobs
        find_existing_jobs returns. Without this, the window stays blocked
        forever and every reader burns its wait budget before falling back.

        The expires_at < now() guard means only rows whose data would already be
        past its ClickHouse TTL can be failed; a live INSERT finishing afterwards
        overwrites FAILED with READY, so at worst a takeover costs one duplicate
        build. The publish wakes waiters that subscribed to the row before it
        expired, so they rescan now instead of at their next poll timeout.
        """
        blocker = PreaggregationJob.objects.filter(
            team=team,
            query_hash=query_hash,
            time_range_start=range_start,
            time_range_end=range_end,
            status=PreaggregationJob.Status.PENDING,
            expires_at__lt=django_timezone.now(),
        ).first()
        if blocker is None:
            return False
        updated = PreaggregationJob.objects.filter(
            id=blocker.id,
            status=PreaggregationJob.Status.PENDING,
        ).update(
            status=PreaggregationJob.Status.FAILED,
            error="Expired while pending (owning executor never finished)",
        )
        if updated > 0:
            publish_job_completion(blocker.id, "failed")
        return updated > 0

    def _try_mark_stale_job_as_failed(self, job: PreaggregationJob) -> bool:
        """
        Try to mark a stale PENDING job as FAILED.

        Uses atomic update with status check to prevent races.
        Returns True if this call marked it, False if another waiter did or status changed.
        """
        updated = PreaggregationJob.objects.filter(
            id=job.id,
            status=PreaggregationJob.Status.PENDING,  # Only if still PENDING
        ).update(
            status=PreaggregationJob.Status.FAILED,
            error="Job was stale (executor may have crashed)",
        )
        if updated > 0:
            publish_job_completion(job.id, "failed")
        return updated > 0

    def _is_job_stale(self, job: PreaggregationJob) -> bool:
        """Check if a PENDING job is stale using Redis-based CH liveness.

        Uses only Redis checks (no PG queries):
        - If CH heartbeat is alive: never stale (query is running)
        - If CH INSERT never started: stale after ch_start_grace_period_seconds
        - If CH INSERT started but heartbeat expired: stale after stale_pending_threshold_seconds
        """
        if is_ch_query_alive(job.team_id, job.id):
            return False

        if not has_ch_query_started(job.id):
            job_age = (django_timezone.now() - job.created_at).total_seconds()
            return job_age > self.ch_start_grace_period_seconds

        job_age = (django_timezone.now() - job.created_at).total_seconds()
        return job_age > self.stale_pending_threshold_seconds

    def _filter_by_freshness(
        self, jobs: list[PreaggregationJob], grace_seconds: float = 0.0
    ) -> list[PreaggregationJob]:
        """Filter jobs by freshness according to the TTL schedule.

        PENDING jobs always pass (they were recently created and we should wait).
        READY jobs must satisfy: created_at + desired_ttl + grace_seconds >= now(), and,
        when the schedule carries a `settling_period_seconds`, a job computed *before* its
        window settled (`created_at < time_range_end + settling_period`) captured
        in-motion data and is only fresh until the settling moment (plus grace): it
        recomputes once the data can no longer change instead of sitting on a long band
        TTL. When the schedule carries a `source_changed_at`, a recent job built before that
        moment is only fresh until then (plus grace). `grace_seconds` is only non-zero for the
        serve-stale path and relaxes every cap uniformly.

        `invalidate_at_window_start` is a hard boundary: stale grace cannot make a
        snapshot taken before the window began cover data arriving after it began.

        This is per-query: a job created by executor A with a long TTL may be
        rejected by executor B using a stricter schedule for the same hash.
        """
        now = django_timezone.now()
        settling_period = self.ttl_schedule.settling_period_seconds
        result = []
        for job in jobs:
            if job.status == PreaggregationJob.Status.PENDING:
                result.append(job)
                continue
            if self.ttl_schedule.invalidate_at_window_start and job.created_at < job.time_range_start <= now:
                continue
            desired_ttl = self.ttl_schedule.get_ttl(job.time_range_start, jittered=True)
            fresh_until = job.created_at + timedelta(seconds=desired_ttl + grace_seconds)
            if settling_period is not None:
                settled_at = job.time_range_end + timedelta(seconds=settling_period)
                if job.created_at < settled_at:
                    fresh_until = min(fresh_until, settled_at + timedelta(seconds=grace_seconds))
            source_changed_at = self.ttl_schedule.source_change_expires_at(job.created_at, job.time_range_end)
            if source_changed_at is not None:
                fresh_until = min(fresh_until, source_changed_at + timedelta(seconds=grace_seconds))
            if fresh_until >= now:
                result.append(job)
        return result

    def _wait_for_notification(self, pubsub: redis_lib.client.PubSub, timeout: float) -> dict | None:
        """Block until a pubsub message arrives or timeout. Extracted for testability."""
        return pubsub.get_message(timeout=timeout)


def ensure_precomputed(
    team: Team,
    insert_query: str | ast.SelectQuery,
    time_range_start: datetime,
    time_range_end: datetime,
    ttl_seconds: int | dict[str, int] | TtlSchedule = DEFAULT_TTL_SECONDS,
    table: LazyComputationTable = LazyComputationTable.PREAGGREGATION_RESULTS,
    placeholders: dict[str, ast.Expr] | None = None,
    sentinel_placeholders: set[str] | None = None,
    query_type: str | None = None,
    spill_to_disk: bool = False,
    wait_timeout_seconds: float | None = None,
    stale_while_revalidate_seconds: float | None = None,
    modifiers: HogQLQueryModifiers | None = None,
    run_inserts: bool = True,
    empty_result_ttl_seconds: int | None = None,
    empty_result_max_age_seconds: int | None = None,
    end_is_data_horizon: bool = False,
    cache_key_context: dict[str, str] | None = None,
    read_after_write: bool = True,
    database: "Database | None" = None,
    insert_settings: Mapping[str, int | str] | None = None,
    insert_deadline: float | None = None,
) -> LazyComputationResult:
    """
    Ensure lazy-computed data exists for the given query and time range.

    This is the manual API for lazy computation. Unlike the automatic transformation,
    the caller provides the INSERT SELECT query directly. The query should produce
    columns matching the target table schema.

    The following columns are added automatically:
    - team_id: Added as the first column
    - job_id: Added as the second column
    - expires_at: Added as the last column (derived from ttl_seconds + safety buffer)

    The following placeholders are added automatically per-job:
    - {time_window_min}: Start of the job's time window (datetime)
    - {time_window_max}: End of the job's time window (datetime)

    Your query MUST use these placeholders to filter data to the correct time range.

    Args:
        team: The team to create lazy-computed data for
        insert_query: A SELECT query, either a string template with {time_window_min} /
                      {time_window_max} placeholders, or a prebuilt SelectQuery AST using
                      ast.Placeholder nodes for those names.
        time_range_start: Start of the overall time range (inclusive)
        time_range_end: End of the overall time range (exclusive)
        ttl_seconds: How long before the data expires. Either:
                     - int: uniform TTL in seconds for all ranges (default 7 days)
                     - dict: maps date strings to TTL values. Keys are parsed using
                       relative_date_parse (e.g. "7d", "24h", "2026-02-15"). The
                       "default" key sets the fallback TTL. Uses team timezone.
        empty_result_ttl_seconds: Caps the TTL of a job that wrote no rows, so a window the
                       source hadn't synced yet doesn't stay cached as zero for the full band
                       TTL. See TtlSchedule.empty_result_ttl_seconds. Ignored when `ttl_seconds`
                       is already a built TtlSchedule — set it on the schedule instead.
        empty_result_max_age_seconds: Bounds which empty windows get that cap, measured from
                       `time_range_end`. See TtlSchedule.empty_result_max_age_seconds. Same
                       caveat: ignored when `ttl_seconds` is already a built TtlSchedule.
        table: The target computation table (default "preaggregation_results")
        placeholders: Additional placeholder values to substitute into the query.
                      time_window_min and time_window_max are added automatically.
        sentinel_placeholders: Placeholder names to replace with fixed sentinel values
                      for hashing. Use this for placeholders whose values change between
                      requests (e.g. datetime.now()) but shouldn't invalidate the cache.
                      The real values are still used at INSERT time.
        wait_timeout_seconds: Wall-clock budget for the executor's compute-and-wait
                      loop (default DEFAULT_WAIT_TIMEOUT_SECONDS). The loop checks the
                      budget before starting each inline INSERT and while polling for
                      other requests' pending jobs, so a completed window always
                      persists as a READY job even when the overall call times out,
                      so repeated calls converge. Use a small value for user-facing
                      requests that have a cheap fallback path.
        stale_while_revalidate_seconds: Mirrors the HTTP `stale-while-revalidate`
                      cache directive (RFC 5861): when set, requests that would
                      otherwise compute inline or wait are served from READY jobs
                      expired within the last N seconds (result comes back with
                      `stale=True`), and the caller is expected to revalidate in the
                      background. Only for user-facing callers with a refresh
                      mechanism; background refreshers must leave this unset or they
                      would serve stale to themselves and never recompute.
        modifiers: HogQL modifiers used when printing the INSERT's SELECT (defaults to
                      the team's default modifiers). NOT part of job identity — the job
                      hash covers the substituted AST and cache_key_context. Callers
                      must include result-changing modifier semantics in cache_key_context.
                      Execution-only modifiers such as sessionIdPushdown need no context.
        cache_key_context: Versioned result semantics not represented in the substituted AST.
                           Use the same effective modifiers for this context and SQL generation.
        end_is_data_horizon: Set True when the insert query bakes `time_range_end`
                      into its own filters, so it stores no rows past it. Job claims
                      then clamp to a historical end instead of claiming the full
                      final day. See LazyComputationExecutor.execute.
        read_after_write: Set False when no caller SELECTs the inserted rows in the
                      same request that ran this ensure (background builders whose
                      readers arrive minutes later). Skips the replica-quorum wait on
                      the INSERT, so builds keep succeeding while a replica is down
                      or stale-registered; the cost is that a reader can miss the
                      newest parts until replication catches up — usually fast, but
                      with no guaranteed bound. The post-build settle wait covers the
                      builder's own read-back; later readers accept the residual risk.
        database: A prebuilt HogQL database to print the INSERT against. Without it, every
                      INSERT builds the team's database from scratch, which costs Postgres reads
                      and CPU per job. A caller that ensures many windows for one team should
                      build it once, userless with warehouse access control bypassed and with
                      the same `modifiers`, and pass it here.
        insert_settings: ClickHouse settings applied last to every INSERT, over the defaults
                      and `spill_to_disk`. For a precompute kind whose INSERT needs more
                      memory or time than the defaults allow.
        insert_deadline: A `time.monotonic()` value. Every INSERT gets the time left until it as
                      its `max_execution_time`, over `insert_settings`. `wait_timeout_seconds`
                      alone only stops the next INSERT from starting, so an INSERT that starts
                      late can run far past the caller's budget.

    Returns:
        ComputationResult with job_ids that can be used to query the data

    Example:
        result = ensure_precomputed(
            team=team,
            insert_query=\"\"\"
                SELECT
                    toStartOfDay(timestamp) as time_window_start,
                    [] as breakdown_value,
                    uniqExactState(person_id) as uniq_exact_state
                FROM events
                WHERE event = '$pageview'
                    AND timestamp >= {time_window_min}
                    AND timestamp < {time_window_max}
                GROUP BY time_window_start
            \"\"\",
            time_range_start=datetime(2024, 1, 1),
            time_range_end=datetime(2024, 1, 8),
            ttl_seconds={
                "0d": 15 * 60,           # current day: 15 min
                "1d": 60 * 60,            # previous day: 1 hour
                "7d": 24 * 60 * 60,       # last week: 1 day
                "default": 7 * 24 * 60 * 60,  # older: 7 days
            },
        )
        # Use result.job_ids to query from the lazy-computed results table
    """
    base_placeholders = placeholders or {}
    _validate_no_reserved_placeholders(base_placeholders)

    if sentinel_placeholders:
        missing = sentinel_placeholders - set(base_placeholders)
        if missing:
            raise ValueError(
                f"sentinel_placeholders {missing} must also be present in placeholders "
                "so real values are available at INSERT time."
            )

    # Parse the query template with sentinel placeholders for stable hashing.
    # time_window_min/max are always sentinelized (managed by the executor).
    # Callers can opt additional placeholders into sentinelization via sentinel_placeholders.
    caller_sentinels: dict[str, ast.Expr] = {
        name: ast.Constant(value=f"__{name.upper()}__") for name in (sentinel_placeholders or set())
    }
    hash_placeholders: dict[str, ast.Expr] = {
        **base_placeholders,
        "time_window_min": ast.Constant(value="__TIME_WINDOW_MIN__"),
        "time_window_max": ast.Constant(value="__TIME_WINDOW_MAX__"),
        **caller_sentinels,
    }
    parsed_for_hash = _resolve_insert_query(insert_query, hash_placeholders)

    # The INSERT's printer asks the same switches for its table, so naming the table here keeps the job identity
    # and the rows under it in step, whichever switch (a modifier, the person's cookie, the project or the
    # instance) picked it.
    cache_key_context = events_table_cache_key_context(team, modifiers, cache_key_context)

    query_info = LazyComputationQuery(
        query=parsed_for_hash,
        table=table,
        timezone=team.timezone,
        cache_key_context=cache_key_context,
    )

    def _run_manual_insert(t: Team, job: PreaggregationJob) -> int:
        print_start = time.monotonic()
        insert_sql, values = _build_manual_insert_sql(
            team=t,
            job=job,
            insert_query=insert_query,
            table=table,
            base_placeholders=base_placeholders,
            modifiers=modifiers,
            database=database,
        )
        print_end = time.monotonic()
        set_ch_query_started(job.id)
        tag_kwargs: dict = {
            "client_query_id": str(job.id),
            "team_id": t.id,
            "precompute_window_start": str(job.time_range_start),
            "precompute_window_end": str(job.time_range_end),
        }
        if query_type:
            tag_kwargs["query_type"] = query_type
        overrides = insert_settings
        if insert_deadline is not None:
            seconds_left = max(1, math.ceil(insert_deadline - time.monotonic()))
            overrides = {**(insert_settings or {}), "max_execution_time": seconds_left}
        execute_start = time.monotonic()
        with tags_context(**tag_kwargs):
            rows_written = _written_rows(
                sync_execute(
                    insert_sql,
                    values,
                    settings=_get_insert_settings(
                        t.id,
                        table,
                        spill_to_disk=spill_to_disk,
                        read_after_write=read_after_write,
                        overrides=overrides,
                        modifiers=modifiers,
                    ),
                )
            )
        # Splits the job's insert_duration_ms: printing builds the team's HogQL database, which can cost
        # as much as the ClickHouse INSERT itself.
        logger.info(
            "lazy_computation.insert_phases",
            team_id=t.id,
            job_id=str(job.id),
            table=str(table),
            print_ms=round((print_end - print_start) * 1000),
            setup_ms=round((execute_start - print_end) * 1000),
            execute_ms=round((time.monotonic() - execute_start) * 1000),
        )
        return rows_written

    # A caller can hand in a fully-built TtlSchedule (e.g. one carrying a max_window_days
    # cap) to bound job width — "switch the schedule"; otherwise parse int/dict as usual.
    ttl_schedule = (
        ttl_seconds
        if isinstance(ttl_seconds, TtlSchedule)
        else parse_ttl_schedule(
            ttl_seconds,
            team.timezone,
            empty_result_ttl_seconds=empty_result_ttl_seconds,
            empty_result_max_age_seconds=empty_result_max_age_seconds,
        )
    )
    if stale_while_revalidate_seconds is not None and stale_while_revalidate_seconds >= expiry_buffer_seconds(table):
        raise ValueError(f"stale_while_revalidate_seconds must be below the expiry buffer of {table}")
    executor = LazyComputationExecutor(
        ttl_schedule=ttl_schedule,
        wait_timeout_seconds=wait_timeout_seconds if wait_timeout_seconds is not None else DEFAULT_WAIT_TIMEOUT_SECONDS,
        stale_while_revalidate_seconds=stale_while_revalidate_seconds,
        run_inserts=run_inserts,
        events_retention_months=(
            None if table in _EVENTS_RETENTION_EXEMPT_TABLES else events_retention_months_for_team(team, team.pk)
        ),
    )
    result = executor.execute(
        team,
        query_info,
        time_range_start,
        time_range_end,
        run_insert=_run_manual_insert,
        end_is_data_horizon=end_is_data_horizon,
    )
    if not read_after_write and result.ready and result.freshly_built and PREAGGREGATION_REPLICATION_SETTLE_SECONDS:
        # The coverage landed during this call and quorum was skipped, so the parts may
        # not have reached the caller's read replica yet. Waiting out the replication
        # lag here is what keeps the caller's immediate read-back (the warmer warming
        # the query cache) from caching a partial result for the full TTL.
        time.sleep(PREAGGREGATION_REPLICATION_SETTLE_SECONDS)
    return result


def _resolve_insert_query(insert_query: str | ast.SelectQuery, placeholders: dict[str, ast.Expr]) -> ast.SelectQuery:
    """Resolve an insert query into a SelectQuery AST with its placeholders filled.

    String callers (web analytics, experiments) carry `{time_window_min/max}` as text; AST callers
    (conversion goals) carry `ast.Placeholder` nodes. `parse_select` substitutes placeholders via the
    same `replace_placeholders`, so both inputs resolve identically.
    """
    if isinstance(insert_query, str):
        resolved: ast.Expr = parse_select(insert_query, placeholders=placeholders)
    else:
        resolved = replace_placeholders(insert_query, placeholders)
    assert isinstance(resolved, ast.SelectQuery)
    return resolved


def _build_manual_insert_sql(
    team: Team,
    job: PreaggregationJob,
    insert_query: str | ast.SelectQuery,
    table: LazyComputationTable,
    base_placeholders: dict[str, ast.Expr] | None = None,
    modifiers: HogQLQueryModifiers | None = None,
    database: "Database | None" = None,
) -> tuple[str, dict]:
    """
    Build INSERT SQL for manual lazy computation.

    Parses the query string with time placeholders for the job's time range,
    then adds team_id, job_id, and expires_at to the SELECT list.

    The query should use {time_window_min} and {time_window_max} placeholders
    for time filtering - these are substituted with the job's time range.
    """
    if base_placeholders:
        _validate_no_reserved_placeholders(base_placeholders)

    # Build placeholders with job-specific time values
    all_placeholders = {
        **(base_placeholders or {}),
        "time_window_min": ast.Constant(value=job.time_range_start),
        "time_window_max": ast.Constant(value=job.time_range_end),
    }

    # Resolve the query with all placeholders — returns a fresh AST we can mutate
    query = _resolve_insert_query(insert_query, all_placeholders)
    assert query.select is not None, "SelectQuery must have select expressions"

    # Add team_id as the first column
    team_id_expr = ast.Alias(alias="team_id", expr=ast.Constant(value=team.id))
    query.select.insert(0, team_id_expr)

    # Add job_id as the second column (after team_id)
    job_id_expr = ast.Alias(
        alias="job_id",
        expr=ast.Call(name="toUUID", args=[ast.Constant(value=str(job.id))]),
    )
    query.select.insert(1, job_id_expr)

    ch_expires_at = _get_ch_expires_at(job, table)
    expires_at_expr = ast.Alias(alias="expires_at", expr=ast.Constant(value=ch_expires_at))
    query.select.append(expires_at_expr)

    # Print to SQL. Materialization is a system, team-scoped process with no request user, so bypass
    # warehouse access control to avoid failing closed in this userless context. Caveat: the native
    # pre-agg table this writes is later read WITHOUT warehouse RBAC, so materialization does not enforce
    # per-source access on reads — a user with dashboard access can see aggregates from warehouse sources
    # they can't query directly. Whether the pre-agg read should re-check source access is an open question.
    context = HogQLContext(
        team_id=team.id,
        team=team,
        enable_select_queries=True,
        limit_top_select=False,
        modifiers=modifiers if modifiers is not None else create_default_modifiers_for_team(team),
        bypass_warehouse_access_control=True,
        database=database,
    )
    select_sql, _ = prepare_and_print_ast(
        query,
        context=context,
        dialect="clickhouse",
    )

    # Build column list from the query's SELECT expressions
    columns = []
    for expr in query.select:
        if isinstance(expr, ast.Alias):
            columns.append(expr.alias)
        else:
            # For non-aliased expressions, we need to infer the column name
            # This shouldn't happen in well-formed queries
            raise ValueError(f"All SELECT expressions must be aliased: {expr}")

    column_list = ", ".join(columns)
    sql = f"INSERT INTO {table} ({column_list})\n{select_sql}"

    return sql, context.values
