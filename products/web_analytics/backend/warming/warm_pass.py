import os
import time
import zlib
import random
import logging
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from django.core.exceptions import ObjectDoesNotExist
from django.db import close_old_connections
from django.utils.dateparse import parse_datetime

import structlog
from prometheus_client import Counter

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import Feature, reset_query_tags, tag_queries
from posthog.event_usage import EventSource
from posthog.exceptions import ClickHouseAtCapacity
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.models import Team
from posthog.models.instance_setting import get_instance_setting
from posthog.query_cache import QueryCache
from posthog.scheduling.jitter import deterministic_offset

from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import WebAnalyticsQueryRunner
from products.web_analytics.backend.warming import demand_selection, replay_runner
from products.web_analytics.backend.warming.predictive import (
    READ_HISTORY_HOURS,
    ShapeDemand,
    arm_for,
    predictive_rollout_percent,
)
from products.web_analytics.backend.warming.read_history import shape_read_hours

logger = structlog.get_logger(__name__)


WARMING_QUERIES_COUNTER = Counter(
    "posthog_web_analytics_warming_queries_total",
    "Web analytics warming outcomes per query shape",
    # outcome: warmed | skipped_fresh | skipped_duplicate | skipped_raw_low_demand |
    # skipped_cold | skipped_already_warmed | skipped_model | failed | unsupported
    # lane: demand (selected by query volume) | preset (selected by a saved filter preset)
    ["outcome", "lane"],
)

WARMING_MODEL_DECISIONS_COUNTER = Counter(
    "posthog_web_analytics_warming_model_decisions_total",
    "What the demand model would do with each scored query shape, by experiment arm",
    ["arm", "decision"],
)


class WarmingPassDeadlineExceeded(Exception):
    pass


_ReadHistory = tuple[dict[str, list[datetime]], set[datetime]]


class _TeamDemand:
    def __init__(self, now: datetime, history_available: bool) -> None:
        self._now = now
        self._history_available = history_available
        self._lock = threading.Lock()
        self._team_locks: dict[int, threading.Lock] = {}
        self._histories: dict[int, Optional[_ReadHistory]] = {}

    def request_probability(self, team_id: int, shape_key: str) -> Optional[float]:
        if not self._history_available:
            return None
        history = self._history(team_id)
        if history is None:
            return None
        shape_hours, project_hours = history
        demand = ShapeDemand.from_history(
            shape_hours=shape_hours.get(shape_key, []), project_hours=project_hours, now=self._now
        )
        return demand.request_probability()

    def _history(self, team_id: int) -> Optional[_ReadHistory]:
        with self._lock:
            team_lock = self._team_locks.setdefault(team_id, threading.Lock())
        with team_lock:
            if team_id not in self._histories:
                self._histories[team_id] = self._load(team_id)
            return self._histories[team_id]

    def _load(self, team_id: int) -> Optional[_ReadHistory]:
        try:
            shape_hours = shape_read_hours(team_id=team_id, now=self._now, hours=READ_HISTORY_HOURS)
        except Exception:
            logger.warning("web_analytics_warming_read_history_failed", team_id=team_id, exc_info=True)
            return None
        return shape_hours, {hour for hours in shape_hours.values() for hour in hours}


# Demand bar for shapes that replay on the raw path (not lazy-eligible). The
# min-2 selection floor is safe for bucket-backed shapes but would let raw
# replays amplify a tenant's two runs into hourly background scans.
RAW_REPLAY_MIN_QUERY_COUNT = 10

# The same bar for preset shapes. Not a bypass: a raw replay is a full live query every
# stale hour, so exempting it entirely is exactly where the lane's cost would blow up.
# But at 10 a preset with a conversion goal (raw-only) would never warm, which is the
# promise the lane exists to keep — so a preset earns its replay at two loads in the
# window instead. The lower floor applies only when the representative variant itself
# ran under the preset, and raw preset replays are further capped per team below.
PRESET_RAW_REPLAY_MIN_QUERY_COUNT = 2

# Raw preset replays a team can warm per pass. Validated preset ids prove membership,
# not that the query matches the preset, so without this cap a team member could tag
# arbitrary expensive raw-only shapes and have the warmer rerun them hourly. One
# preset's worth of shapes keeps the conversion-goal promise while bounding the
# amplification to a fraction of the lane's overall budget.
PRESET_LANE_MAX_RAW_SHAPES_PER_TEAM = demand_selection.PRESET_LANE_MAX_SHAPES_PER_PRESET

# Worker threads for the warm pass. The pass is IO-bound (cache checks, CH
# reads/inserts), so a pool cuts wall time at the widened selection size. A cold
# first run is dominated by per-day bucket builds — hundreds of thousands of them
# — so this is the main throughput lever, but raising it adds load to the offline
# ClickHouse pool. Overridable via WEB_ANALYTICS_WARMING_SHARD_THREADS without
# a redeploy; the pool is fixed for the life of a pass, so a change applies when
# the next run starts. This is the fallback when the setting is unset.
WARMING_SHARD_THREADS = 6

# Fallback shard count for the sharded warm pass (see split_warmable_queries);
# overridable live via WEB_ANALYTICS_WARMING_SHARDS. Total ClickHouse-side
# concurrency is shards x per-shard threads.
WARMING_SHARDS = 8

# Heartbeat cadence for the warm pass. Cold bucket builds run ~1s each, so a full
# selection can take hours; without a heartbeat the op is silent start to finish
# and a long run is indistinguishable from a hung one.
WARMING_PROGRESS_LOG_INTERVAL_SECONDS = 120

# Full per-shape wall-clock (runner construction, cache lookups, and the warm
# itself) above which the shape's log line escalates to WARNING.
# Aggregate counters say a run is slow but not WHICH shapes made it slow — the
# forensic gap when diagnosing why passes overrun (deep ranges rebuilding, bucket
# identity churn re-warming old days, one team's pathological filters).
WARMING_SLOW_SHAPE_SECONDS = 15

# A ClickHouse node dying mid-pass can leave every worker thread blocked in a
# socket read that never returns: no futures complete, the heartbeat (which
# lives in the consumption loop) goes silent, and because pool threads are
# non-daemon the process cannot even exit — the run wedges indefinitely,
# mutual exclusion then blocks every subsequent scheduled tick, and the fleet
# goes stale until a human terminates the run. If nothing has completed for
# this long WHILE there is still queued work beyond the in-flight set (threads
# should be turning over constantly), the pass is presumed wedged and the
# process hard-exits so Dagster records a step failure and the next tick runs.
# A quiet tail (pending <= concurrency, e.g. one slow deep-range straggler) is
# legitimate and only logs.
WARMING_STALL_TIMEOUT_SECONDS = 1800

# A quiet tail (pending <= concurrency) gets this many consecutive stall
# windows before it is also presumed wedged: a legitimately slow straggler is
# bounded by ClickHouse-side execution timeouts at minutes, so zero completions
# among only in-flight shapes for this long has no innocent explanation.
WARMING_TAIL_STALL_WINDOWS = 3

# The no-progress guard above cannot catch a pass that crawls: a poisoned
# shard completing a handful of shapes per window keeps resetting it while
# holding the job's single run slot, so every scheduled tick is skipped and
# the fleet goes stale until a human terminates the run (observed as one shard
# at ~70 shapes/hour blocking all warming for two days). A healthy full pass
# finishes well inside an hour; one still running after this long is not
# serving its purpose, so it fails and the next tick starts fresh.
WARMING_PASS_DEADLINE_SECONDS = 3 * 3600

# After cancellation/crash, how long healthy in-flight shapes get to finish
# before the process exits hard rather than hanging on a blocked thread join.
WARMING_CANCEL_GRACE_SECONDS = 60

# The hourly schedule starts each team at its own offset inside this window, so
# the pass does not send every team's first queries to the offline ClickHouse
# pool in the same minute. Keep the window well below WARMING_STALL_TIMEOUT_SECONDS:
# a shard whose first team is released later than the stall timeout completes
# nothing in that time, and the stall guard then kills a healthy pass.
WARMING_RELEASE_WINDOW_SECONDS = 20 * 60

# The warmer shares its per-user ClickHouse query budget with every other
# Dagster job (the `dagster` CH user has a hard simultaneous-query cap on the
# sessions cluster), so a co-tenant burst surfaces here as 202/AtCapacity even
# when the warmer itself is within budget. Those bursts are seconds-long;
# failing the shape defers it a whole hour. A couple of jittered retries ride
# them out, and sleeping in the worker thread throttles the pool exactly while
# the cluster is saturated. Persistent saturation still fails fast: with the
# cap sustained, each shape costs at most ~2 sleeps before reporting "failed".
WARMING_CAPACITY_RETRIES = 2

WARMING_CAPACITY_BACKOFF_RANGE_SECONDS = (5.0, 15.0)

# The shape-level staleness threshold is a fixed wall-clock delta, so shapes
# warmed together go stale together: any bulk pass (a cold drain, a deploy
# rotating cache hashes) synchronizes the fleet and every later run inherits a
# multi-hour expiry storm that monopolizes the hourly cadence until phases
# drift apart on their own. Evaluating staleness with the entry aged by a
# bounded offset warms each shape a little early — never late, so served
# freshness is untouched.
#
# The offset is seeded with (shape, last_refresh), not the shape alone: the
# warmer only samples staleness at run ticks, and with a threshold that is a
# whole number of ticks, every fixed offset below one tick collapses onto the
# same tick — a synchronized cohort would march in formation forever. Seeding
# with last_refresh keeps the offset stable between runs within a cycle (no
# flapping) but re-draws it each time the shape warms, so every cycle each
# shape independently lands one tick earlier or not — a synchronized cohort
# decays geometrically instead of persisting. Mean cost is ~30min early on a
# multi-hour cycle (~+10-15% warms), well inside the sharded pass's headroom.
WARMING_STALENESS_JITTER_MAX_SECONDS = 3600


def _staleness_jitter(normalized_query_hash: object, last_refresh: datetime) -> timedelta:
    # crc32, not hash(): str hashing is salted per process, and the offset must
    # be reproducible across runs or it re-randomizes each hour and shapes flap.
    seed = f"{normalized_query_hash}:{last_refresh.isoformat()}".encode()
    return timedelta(seconds=zlib.crc32(seed) % WARMING_STALENESS_JITTER_MAX_SECONDS)


def _team_still_exists(team_id: int) -> bool:
    # Thin DB boundary so tests can pin the answer: pool worker threads hold their
    # own connections, which can't see a TestCase's uncommitted rows.
    return Team.objects.filter(pk=team_id).exists()


def merge_shard_metadata(results: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for result in results:
        for key, value in result.items():
            merged[key] = merged.get(key, 0) + value if isinstance(value, int) else value
    return merged


def warm_queries(
    log: logging.Logger, mode: str, queries: list[dict], release_window: timedelta = timedelta(0)
) -> dict[str, Any]:
    team_ids = {q["team_id"] for q in queries}
    teams: dict[int, Team] = {t.pk: t for t in Team.objects.filter(pk__in=team_ids)}
    missing_teams = team_ids - teams.keys()
    if missing_teams:
        log.warning(f"{len(missing_teams)} teams not found, skipping their shapes")

    # Selection groups by raw JSON text, so differently-encoded rows can
    # normalize to one cache key; first worker to claim it warms, the rest skip.
    seen_cache_keys: set[tuple[int, str]] = set()
    # Raw (non-lazy) preset replays warmed this pass, per team — see the budget gate below.
    raw_preset_replays_by_team: dict[int, int] = {}
    seen_lock = threading.Lock()

    rollout_percent = predictive_rollout_percent()
    demand = _TeamDemand(
        now=datetime.now(UTC),
        history_available=bool(get_instance_setting("WEB_ANALYTICS_SHAPE_READ_HISTORY_ENABLED")),
    )
    model_threshold = get_instance_setting("WEB_ANALYTICS_PREDICTIVE_WARMING_THRESHOLD_PERCENT") / 100

    release_after = {
        team_id: deterministic_offset(str(team_id), release_window).total_seconds() for team_id in team_ids
    }
    # Submitted in release order, so a worker never waits on a late team while
    # shapes that are already released queue behind it.
    queries = sorted(queries, key=lambda query_info: release_after[query_info["team_id"]])
    stop_releasing = threading.Event()

    def _warm_one(query_info: dict) -> str:
        release_in = release_after[query_info["team_id"]] - (time.monotonic() - started_at)
        # The wait ends early on cancellation, so a worker that has not started
        # its shape does not use up the cancellation grace period.
        if release_in > 0 and stop_releasing.wait(release_in):
            return "cancelled"
        # One line per shape, every outcome — deliberately verbose (~a line per
        # selected shape per run). Warm passes have repeatedly been slow for
        # reasons aggregate counters couldn't attribute (bucket identity churn,
        # deep-range rebuilds); per-shape logs make the composition greppable.
        started = time.monotonic()
        outcome = _warm_one_inner(query_info)
        seconds = round(time.monotonic() - started, 2)
        try:
            query_json = query_info.get("query_json") or {}
            date_range = query_json.get("dateRange") if isinstance(query_json, dict) else None
            emit = logger.warning if seconds >= WARMING_SLOW_SHAPE_SECONDS else logger.info
            emit(
                "web_analytics_warming_shape",
                outcome=outcome,
                seconds=seconds,
                team_id=query_info.get("team_id"),
                kind=query_json.get("kind") if isinstance(query_json, dict) else None,
                breakdown_by=query_json.get("breakdownBy") if isinstance(query_json, dict) else None,
                date_from=date_range.get("date_from") if isinstance(date_range, dict) else None,
                replay_date_from=query_info.get("_replay_date_from"),
                was_cold=query_info.get("_was_cold"),
                capacity_retries=query_info.get("_capacity_retries"),
                normalized_query_hash=query_info.get("normalized_query_hash"),
                lane="preset" if query_info.get("preset_ids") else "demand",
                preset_ids=query_info.get("preset_ids") or None,
                warming_arm=query_info.get("_warming_arm"),
                request_probability=query_info.get("_request_probability"),
            )
        except Exception:
            # Observability must never abort the pass: a malformed shape already
            # produced its outcome above; a logging error is not a warm failure.
            logger.exception("web_analytics_warming_shape_log_failed")
        return outcome

    def _warm_one_inner(query_info: dict) -> str:
        # Labels every outcome below, so the lane's cost is separable from the demand
        # lane's in Grafana without re-deriving it from the selection.
        lane = "preset" if query_info.get("preset_ids") else "demand"
        team = teams.get(query_info["team_id"])
        if team is None:
            return "team_missing"
        query_json = query_info["query_json"]

        try:
            # Query tags are thread-local, so they must be set here in the worker
            # — not in the op thread — or the replay loses its background-warming
            # identity, which both the lazy gate's rollout bypass and the
            # selection's self-feedback exclusion key on (the eager warmer's
            # missing-tags warnings came from exactly this). Reset first: pool
            # threads are reused, and tags a previous shape's runner added
            # (client_query_id, cache key, …) would otherwise leak into this one.
            reset_query_tags()
            tag_queries(
                team_id=team.pk,
                trigger="webAnalyticsQueryWarming",
                feature=Feature.CACHE_WARMUP,
                ch_user=ClickHouseUser.WEB_ANALYTICS,
            )

            query_json = replay_runner.maybe_opt_into_lazy_precompute(query_json)

            # None only for kinds without a get_query_runner branch — the backstop
            # for runnerless kinds the selection doesn't know to exclude yet.
            # Validation errors on supported kinds still raise into the failure path.
            replay = replay_runner.build_replay_runner(team, query_json, query_info.get("observed_date_froms", []))
            runner = replay.runner
            query_json = replay.query_json
            lazy_eligible = replay.lazy_eligible
            # Stashed for the wrapper's per-shape log: the REPLAYED range (after
            # widening/deepening) is what actually executes, and it differs from
            # the selected shape's range in exactly the cases worth debugging.
            query_info["_replay_date_from"] = (query_json.get("dateRange") or {}).get("date_from")
            if runner is None:
                WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="unsupported").inc()
                return "unsupported"

            # Raw-path replays keep the pre-widening demand bar: a lazy-eligible
            # shape amortizes into shared immutable buckets (steady-state cost is
            # one cheap today-bucket refresh), but an ineligible shape replays as
            # a full live query every stale hour — with the min-2 floor a tenant
            # could mint MAX_SHAPES_PER_TEAM such shapes from two runs each and
            # have the warmer amplify them outside request throttles. Gate on the
            # representative variant's own demand, not the shape-wide sum: raw
            # replays aren't shared across variants, so a rarely-run expensive
            # variant must not inherit a popular sibling's count.
            raw_floor = (
                PRESET_RAW_REPLAY_MIN_QUERY_COUNT
                if lane == "preset" and query_info.get("representative_preset_tagged")
                else RAW_REPLAY_MIN_QUERY_COUNT
            )
            if not lazy_eligible and query_info.get("representative_query_count", 0) < raw_floor:
                WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_raw_low_demand").inc()
                return "skipped_raw_low_demand"

            arm = arm_for(team.pk, rollout_percent)
            query_info["_warming_arm"] = arm
            if isinstance(runner, WebAnalyticsQueryRunner):
                probability = demand.request_probability(team.pk, runner.shape_key)
                query_info["_request_probability"] = probability
                if probability is not None:
                    model_warms = probability >= model_threshold
                    WARMING_MODEL_DECISIONS_COUNTER.labels(arm=arm, decision="warm" if model_warms else "skip").inc()
                    if arm == "predictive" and not model_warms:
                        WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_model").inc()
                        return "skipped_model"

            cache_key = runner.get_cache_key()
            with seen_lock:
                if (team.pk, cache_key) in seen_cache_keys:
                    WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_duplicate").inc()
                    return "skipped_duplicate"
                seen_cache_keys.add((team.pk, cache_key))

            freshness = QueryCache(team_id=team.pk, cache_key=cache_key).freshness()
            query_info["_was_cold"] = freshness is None

            # The cache entry doubles as the warm/cold discriminator: a shape
            # warmed at least once has one (possibly stale); a never-warmed shape
            # doesn't. refresh keeps the warm set fresh without paying for cold
            # builds; backfill expands coverage without re-touching the warm set.
            if mode == "refresh" and freshness is None:
                WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_cold").inc()
                return "skipped_cold"
            if mode == "backfill" and freshness is not None:
                WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_already_warmed").inc()
                return "skipped_already_warmed"

            # The probe answers from Redis alone: S3-backed entries carry last_refresh in the
            # pointer record, so no blob is fetched to make the staleness decision.
            if freshness is not None and freshness.last_refresh is not None:
                last_refresh = parse_datetime(freshness.last_refresh)
                aged_refresh = (
                    last_refresh - _staleness_jitter(query_info["normalized_query_hash"], last_refresh)
                    if last_refresh
                    else None
                )
                if not runner._is_stale(aged_refresh):
                    WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_fresh").inc()
                    return "skipped_fresh"

            # A raw replay is a full live query, so the lane's low floor alone would let one
            # team turn a handful of preset loads into hundreds of hourly scans. Budget is
            # consumed here, after every skip gate, so fresh or duplicate shapes don't burn it.
            if lane == "preset" and not lazy_eligible:
                with seen_lock:
                    used = raw_preset_replays_by_team.get(team.pk, 0)
                    if used >= PRESET_LANE_MAX_RAW_SHAPES_PER_TEAM:
                        WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="skipped_raw_over_budget").inc()
                        return "skipped_raw_over_budget"
                    raw_preset_replays_by_team[team.pk] = used + 1

            # TODO: We shouldn't try to run a query if it failed last run
            # Blocking-always, not the stale-checking default: run() re-checks
            # staleness internally against the entry's true last_refresh, so a
            # jitter-early warm would silently return the still-fresh cached
            # response and the early refresh — the whole point of the jitter —
            # would never happen. The warmer has already made the staleness
            # decision above; run() must not second-guess it.
            for attempt in range(WARMING_CAPACITY_RETRIES + 1):
                try:
                    runner.run(
                        execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
                        analytics_props={"source": EventSource.CACHE_WARMING},
                    )
                    break
                except ClickHouseAtCapacity:
                    query_info["_capacity_retries"] = attempt + 1
                    if attempt == WARMING_CAPACITY_RETRIES:
                        raise
                    time.sleep(random.uniform(*WARMING_CAPACITY_BACKOFF_RANGE_SECONDS))
            WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="warmed").inc()
            return "warmed"
        except Exception as e:
            # A team deleted after the teams dict was loaded (the 14-day demand
            # window churns teams out) surfaces as a DoesNotExist from
            # get_cache_key: it reads a team extension via get-or-create, whose
            # create hits the team foreign key and leaves the lookup raising the
            # extension's DoesNotExist. That's not a warming failure — skip it
            # quietly rather than logging a traceback and firing error tracking
            # for every churned team. Verified against the DB rather than keyed on
            # the exception type alone: other models raise DoesNotExist too (a
            # cohort filter whose cohort was deleted mid-window), and for a live
            # team those are genuine failures that must still report.
            if isinstance(e, ObjectDoesNotExist) and not _team_still_exists(team.pk):
                return "team_missing"
            # Module logger, not the pass log: Dagster's log manager isn't
            # guaranteed thread-safe, and workers fail concurrently.
            logger.exception(
                "web_analytics_warming_shape_failed",
                team_id=team.pk,
                normalized_query_hash=query_info["normalized_query_hash"],
            )
            capture_exception(e)
            WARMING_QUERIES_COUNTER.labels(lane=lane, outcome="failed").inc()
            return "failed"
        finally:
            # Pool threads hold their own Django connections; drop expired ones so
            # a long pass doesn't accumulate stale connections per thread.
            close_old_connections()

    # Clamped: a non-positive value would abort every run at pool construction and
    # an oversized one can exhaust process threads. The pool is fixed for the life
    # of the pass, so a settings change applies when the next run starts.
    concurrency_setting = get_instance_setting("WEB_ANALYTICS_WARMING_SHARD_THREADS")
    concurrency = min(64, max(1, WARMING_SHARD_THREADS if concurrency_setting is None else concurrency_setting))
    outcomes: dict[str, int] = {}
    total = len(queries)
    processed = 0
    started_at = time.monotonic()
    last_log_at = started_at
    log.info(
        f"Warming {total} shapes across {len(teams)} teams (mode={mode}, concurrency={concurrency}, "
        f"release window={int(release_window.total_seconds())}s)"
    )
    # No `with` block: the context manager's exit calls shutdown(wait=True),
    # which joins worker threads — on the exceptional paths below that would
    # re-block on the very wedged threads this code exists to escape.
    pool = ThreadPoolExecutor(max_workers=concurrency)
    pending: set = set()
    try:
        # Futures are consumed by completion, not input order: with pool.map one
        # slow early shape would block this loop — and the heartbeat — while later
        # workers finish thousands of shapes. Consuming on the op thread also keeps
        # the pass log here safe, unlike the worker-thread logging inside _warm_one.
        futures = [pool.submit(_warm_one, query_info) for query_info in queries]
        pending = set(futures)
        empty_waits = 0
        while pending:
            # The wait is truncated to the remaining deadline so a quiet window
            # cannot overshoot it by a full stall timeout. A truncated empty
            # wait lands in the deadline raise below before the stall guard, so
            # the shortened window never counts as a stall observation.
            remaining = WARMING_PASS_DEADLINE_SECONDS - (time.monotonic() - started_at)
            done, pending = wait(
                pending,
                timeout=min(WARMING_STALL_TIMEOUT_SECONDS, max(1.0, remaining)),
                return_when=FIRST_COMPLETED,
            )
            if pending and time.monotonic() - started_at > WARMING_PASS_DEADLINE_SECONDS:
                # Raising (not os._exit) routes through the cancellation path
                # below: the backlog is cancelled, healthy in-flight shapes get
                # the bounded grace, and only truly wedged threads hard-exit.
                raise WarmingPassDeadlineExceeded(
                    f"Warming pass still running after {WARMING_PASS_DEADLINE_SECONDS // 3600}h with "
                    f"{len(pending)} shapes left ({processed}/{total} processed) — failing the pass so "
                    f"the next scheduled run takes over instead of holding the schedule slot"
                )
            if not done:
                empty_waits += 1
                # Queued work beyond the in-flight set means threads should be
                # turning over constantly — one silent window is definitive. A
                # quiet tail gets WARMING_TAIL_STALL_WINDOWS before the same
                # verdict, so a single slow straggler isn't killed but a fully
                # wedged tail cannot spin forever.
                if len(pending) > concurrency or empty_waits >= WARMING_TAIL_STALL_WINDOWS:
                    log.error(
                        f"No shape completed in {empty_waits * WARMING_STALL_TIMEOUT_SECONDS}s with {len(pending)} "
                        f"shapes pending — presuming worker threads wedged on dead connections; exiting so the "
                        f"step fails and the next scheduled run takes over"
                    )
                    pool.shutdown(wait=False, cancel_futures=True)
                    # Blocked pool threads are non-daemon: a raise would still hang
                    # at interpreter shutdown joining them. Hard exit is the only
                    # way out of a wedged process; Dagster records a step failure.
                    os._exit(1)
                log.warning(
                    f"No shape completed in {WARMING_STALL_TIMEOUT_SECONDS}s with only {len(pending)} in flight "
                    f"— slow tail (window {empty_waits}/{WARMING_TAIL_STALL_WINDOWS}), still waiting"
                )
                continue
            empty_waits = 0
            for future in done:
                outcome = future.result()
                outcomes[outcome] = outcomes.get(outcome, 0) + 1
                processed += 1
            now = time.monotonic()
            if now - last_log_at >= WARMING_PROGRESS_LOG_INTERVAL_SECONDS:
                elapsed = now - started_at
                rate = processed / elapsed
                eta_min = (total - processed) / rate / 60 if rate > 0 else 0
                breakdown = ", ".join(f"{k}={v}" for k, v in sorted(outcomes.items()))
                log.info(
                    f"Warming progress: {processed}/{total} ({100 * processed // total}%) "
                    # Cold passes run well under 1 shape/s, so only per-minute
                    # precision distinguishes slow-but-healthy progress from the
                    # crawl the pass deadline guards against.
                    f"at {rate * 60:.0f}/min, ETA ~{eta_min:.0f}m — {breakdown}"
                )
                last_log_at = now
        pool.shutdown(wait=False)
    except BaseException:
        # Cancellation or a crash must not drain the queued backlog (observed as
        # a cancelled run that kept warming for hours), and must not block on a
        # wedged in-flight thread either. Cancel the queue, give healthy
        # in-flight shapes a bounded grace to finish, then exit hard if any
        # remain — re-raising with blocked threads alive would just hang again
        # at the interpreter's exit join.
        stop_releasing.set()
        pool.shutdown(wait=False, cancel_futures=True)
        # wait() can report shutdown-cancelled futures as pending even though they are done.
        pending = {future for future in pending if not future.done()}
        if pending:
            _, still_pending = wait(pending, timeout=WARMING_CANCEL_GRACE_SECONDS)
            if still_pending:
                # Not log.exception: the interesting fact is the wedged threads,
                # not the (expected) cancellation traceback.
                log.error(  # noqa: TRY400
                    f"{len(still_pending)} in-flight shapes still running {WARMING_CANCEL_GRACE_SECONDS}s "
                    f"after cancellation — exiting hard instead of hanging on the thread join"
                )
                os._exit(1)
        raise

    queries_warmed = outcomes.get("warmed", 0)
    queries_skipped = outcomes.get("skipped_fresh", 0)
    queries_failed = outcomes.get("failed", 0)
    queries_unsupported = outcomes.get("unsupported", 0)

    final_breakdown = ", ".join(f"{k}={v}" for k, v in sorted(outcomes.items()))
    log.info(
        f"Warmed {queries_warmed} queries in {(time.monotonic() - started_at) / 60:.1f}m "
        f"(mode={mode}: {final_breakdown})"
    )
    return {
        "queries_warmed": queries_warmed,
        "queries_skipped": queries_skipped,
        "queries_skipped_duplicate": outcomes.get("skipped_duplicate", 0),
        "queries_skipped_raw_low_demand": outcomes.get("skipped_raw_low_demand", 0),
        "queries_skipped_cold": outcomes.get("skipped_cold", 0),
        "queries_skipped_already_warmed": outcomes.get("skipped_already_warmed", 0),
        "teams_missing": outcomes.get("team_missing", 0),
        "queries_failed": queries_failed,
        "queries_unsupported": queries_unsupported,
        "concurrency": concurrency,
        "mode": mode,
    }


def scope_queries(queries: list[dict], *, mode: str, team_ids: list[int], limit: int) -> list[dict]:
    if mode not in ("full", "refresh", "backfill"):
        raise ValueError(f"Unknown warming mode {mode!r} (expected full, refresh, or backfill)")
    if team_ids:
        wanted = set(team_ids)
        queries = [q for q in queries if q["team_id"] in wanted]
    if limit > 0:
        queries = queries[:limit]
    return queries


def warming_shard_count() -> int:
    shards_setting = get_instance_setting("WEB_ANALYTICS_WARMING_SHARDS")
    # `if None` rather than `or`: an explicit 0 must clamp to the documented
    # minimum of one shard, not silently fall back to the default of eight.
    return min(16, max(1, WARMING_SHARDS if shards_setting is None else shards_setting))
