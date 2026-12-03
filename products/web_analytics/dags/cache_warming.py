import os
import re
import gzip
import json
import time
import zlib
import random
import logging
import threading
import statistics
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import close_old_connections
from django.utils.dateparse import parse_datetime

import dagster
import structlog
from dagster import Backoff, Jitter, RetryPolicy
from prometheus_client import Counter, Gauge
from pydantic import Field

from posthog.hogql.constants import LimitContext

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_log_archive import QUERY_LOG_ARCHIVE_DATA_TABLE
from posthog.clickhouse.query_tagging import Feature, Product, reset_query_tags, tag_queries, tags_context
from posthog.dags.common import JobOwners, LogContext, ProcessLogContext, run_in_processes
from posthog.event_usage import EventSource
from posthog.exceptions import ClickHouseAtCapacity
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode, get_query_runner_or_none
from posthog.models import Team
from posthog.models.instance_setting import get_instance_setting
from posthog.query_cache import QueryCache
from posthog.scheduling.jitter import deterministic_offset
from posthog.settings import CLICKHOUSE_CLUSTER
from posthog.storage import object_storage

from products.analytics_platform.backend.lazy_computation.stale_policy import SHARED_BACKGROUND_WARMING_TRIGGERS
from products.web_analytics.backend.hogql_queries.web_analytics_query_runner import WebAnalyticsQueryRunner
from products.web_analytics.backend.hogql_queries.web_goals_lazy_precompute import (
    can_use_lazy_precompute as can_use_goals_lazy_precompute,
)
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
    BACKGROUND_WARMING_TRIGGERS,
    MAX_PRECOMPUTE_DAYS,
    SHAPE_CAP_KEY_IGNORED_QUERY_FIELDS,
    get_sticky_warm_shapes,
    is_team_above_volume_floor,
    publish_volume_floor_teams,
)
from products.web_analytics.backend.hogql_queries.web_overview_lazy_precompute import (
    can_use_lazy_precompute as can_use_overview_lazy_precompute,
)
from products.web_analytics.backend.hogql_queries.web_stats_frustration_lazy_precompute import (
    can_use_lazy_precompute as can_use_frustration_lazy_precompute,
)
from products.web_analytics.backend.hogql_queries.web_stats_lazy_precompute import (
    can_use_lazy_precompute as can_use_stats_lazy_precompute,
)
from products.web_analytics.backend.hogql_queries.web_stats_paths_lazy_precompute import (
    can_use_lazy_precompute as can_use_paths_lazy_precompute,
)
from products.web_analytics.backend.hogql_queries.web_vitals_paths_lazy_precompute import (
    can_use_lazy_precompute as can_use_vitals_paths_lazy_precompute,
)
from products.web_analytics.backend.warming.predictive import (
    READ_HISTORY_HOURS,
    ShapeDemand,
    arm_for,
    predictive_rollout_percent,
)
from products.web_analytics.backend.warming.read_history import shape_read_hours
from products.web_analytics.dags.web_preaggregated_utils import check_for_concurrent_runs

if TYPE_CHECKING:
    from posthog.hogql_queries.query_runner import QueryRunner

WARMING_SHAPES_SELECTED_GAUGE = Gauge(
    "posthog_web_analytics_warming_shapes_selected",
    "Number of hot query shapes selected for web analytics warming in the last run",
)
WARMING_PRESET_SHAPES_SELECTED_GAUGE = Gauge(
    "posthog_web_analytics_warming_preset_shapes_selected",
    "Number of selected shapes attributed to a saved filter preset in the last run",
)
WARMING_PRESETS_SELECTED_GAUGE = Gauge(
    "posthog_web_analytics_warming_presets_selected",
    "Number of distinct saved filter presets the last selection kept shapes for",
)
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

logger = structlog.get_logger(__name__)

cache_warming_retry_policy = RetryPolicy(
    max_retries=3,
    delay=2,
    backoff=Backoff.EXPONENTIAL,
    jitter=Jitter.FULL,
)


# Query kinds that carry the `useWebAnalyticsPrecompute` per-query toggle.
LAZY_PRECOMPUTE_QUERY_KINDS = frozenset(
    {"WebStatsTableQuery", "WebOverviewQuery", "WebGoalsQuery", "WebVitalsPathBreakdownQuery"}
)

# Per-team ceiling on selected shapes. Bounds how much hourly background compute a
# single tenant can claim by running many distinct shapes past the demand threshold
# (the queries replay outside the tenant's own request throttles).
MAX_SHAPES_PER_TEAM = 100

# The preset lane: shapes a team ran while a saved filter preset was applied. Exploration
# rarely clears the demand floor, so without this a preset stays permanently cold — which
# is the whole reason someone saved it. The lane is bounded on three axes instead, all
# enforced in Python against Postgres after the scan (ClickHouse can't see which presets
# exist), so a client that invents preset ids in its query tags buys nothing.
PRESET_LANE_MAX_PRESETS_PER_TEAM = 15
# One dashboard render is ~15-20 distinct shapes; the headroom covers tab clicks and
# breakdown re-sorts made with the preset still applied.
PRESET_LANE_MAX_SHAPES_PER_PRESET = 25
# Backstop for the union across a team's presets — they overlap heavily in practice, so
# this bites well before 15 x 25 would.
PRESET_LANE_MAX_SHAPES_PER_TEAM = 250
# Bound on the preset ids collected per shape in ClickHouse, and on their length, so a
# hostile client can't balloon the aggregate state before Postgres ever sees the ids.
# The length matches WebAnalyticsFilterPreset.short_id's max_length.
PRESET_LANE_MAX_IDS_PER_SHAPE = 10
PRESET_ID_MAX_LENGTH = 12

# Demand is selected by API query kind, not by query_type tag: the tag
# vocabulary is a growing zoo of strategy variants (no_join, session_id_set,
# lazy reads, per-breakdown inserts, …) and enumerating it would silently drop
# new variants from warming. Every kind in the web analytics family starts with
# "Web" (WebOverviewQuery, WebStatsTableQuery, WebVitalsQuery, …).
WARMABLE_QUERY_KIND_PREFIX = "Web"

# Web-family kinds with no get_query_runner branch (they execute through other
# paths). Excluded in the selection so they don't consume the capped slots or
# inflate dry-run counts; warm_queries_op's `unsupported` outcome remains the
# backstop for any future runnerless kind not yet listed here.
UNWARMABLE_QUERY_KINDS = ("WebVitalsQuery",)

# Internal helper rows of a single API call (bucket builds, id-set preflights);
# counting them would double-count demand for teams on those strategies.
INTERNAL_QUERY_TYPE_SUFFIXES = ("_lazy_insert", "_preflight")
_INTERNAL_QUERY_TYPE_FILTER = " OR ".join(f"endsWith(query_type, '{s}')" for s in INTERNAL_QUERY_TYPE_SUFFIXES)

# Request kind (top-level log_comment `kind`) excluded from the system.query_log demand selection.
# Temporal-kind requests are batch/scheduled workflows that run web queries
# across nearly every team; counting them made the selection reflect background
# traffic rather than real dashboard usage. UI and personal-API-key requests are
# kept — those are the reads warming is meant to keep fast.
EXCLUDED_REQUEST_KIND = "temporal"

# What counts as demand on the query_log_archive path. The archive has no
# `trigger` column, so it can't exclude background replays by trigger. They are
# told apart by kind and task id instead: the warmer's own replays run from
# Dagster with no kind, stale revalidation and warmingV2 run as celery under
# their own task names, and batch workflows run as temporal. UI and
# personal-API-key reads are `request`. A UI read that executes asynchronously
# (a dashboard tile, a scene's async load) is also user demand, but the celery
# prerun tags it kind=celery/id=<task name> and process_query_task lets those
# tags win over the inherited request tags, so in the archive it is a celery
# row whose id is the async query task. Keep this in step with
# _fetch_active_wa_team_ids in eager_web_analytics_precompute.py.
DEMAND_REQUEST_KIND = "request"
ASYNC_QUERY_TASK_KIND = "celery"
ASYNC_QUERY_TASK_ID = "posthog.tasks.tasks.process_query_task"

# Read-bytes ceiling for the demand-selection scan. The 14-day fleet-wide
# system.query_log scan (the preset-lane path) reads ~40 TiB, over the default
# cap, so it's raised — but to a finite value (~150 TiB, generous headroom for
# fleet growth) rather than 0, so the ClickHouse kill switch's overload cap still
# clamps it during an overload.
_SELECTION_MAX_BYTES_TO_READ = 150 * 1024**4

# Demand-selection source fragments. Both sources yield the same row columns
# (team_id, query_json_raw, web_query_kind, query_type, request_kind, feature,
# request_id) plus the columns its own demand filter reads, so one aggregation
# serves both.
#
# query_log_archive holds one row per query chain, with the log_comment tags in
# typed lc_* columns. Its sort key starts with the chain's start hour, so the
# window filter prunes by primary key, and the LowCardinality lc_query__kind
# filter skips the query JSON of every non-web row. The table is an
# AggregatingMergeTree read without FINAL, so a chain can still be split across
# unmerged rows. is_initial_query keeps only the row that holds the initial query,
# which is the only row with lc_query filled, and counting distinct
# initial_query_id makes a duplicate row harmless.
_ARCHIVE_ROW_COLUMNS = """
                team_id,
                lc_query AS query_json_raw,
                -- From the query JSON, not lc_query__kind. lc_query__kind holds a
                -- wrapped source's kind (WebVitalsQuery wraps a TrendsQuery), so
                -- the lc_query__kind prefilter below drops any web kind with a
                -- non-web source. That is safe only while all such kinds are in
                -- UNWARMABLE_QUERY_KINDS.
                JSONExtractString(lc_query, 'kind') AS web_query_kind,
                lc_query_type AS query_type,
                lc_kind AS request_kind,
                lc_id AS request_task_id,
                lc_feature AS feature,
                initial_query_id AS request_id"""
_ARCHIVE_SOURCE = f"""
            FROM {QUERY_LOG_ARCHIVE_DATA_TABLE}
            WHERE
                initial_query_start_time >= now() - INTERVAL %(days)s DAY
                AND startsWith(lc_query__kind, %(kind_prefix)s)
                AND is_initial_query
                AND type = 'QueryFinish'
                AND query_kind = 'Select'"""
_ARCHIVE_DEMAND_FILTER = """(
                request_kind = %(demand_request_kind)s
                OR (request_kind = %(async_query_task_kind)s AND request_task_id = %(async_query_task_id)s)
            )"""

# system.query_log keeps the preset_id tag the archive drops, so the preset lane
# still reads it. Dagster connects to offline nodes, while the user traffic to
# replay lands on other replicas, hence clusterAllReplicas. Web rows are spread
# through every granule, so no row filter here reduces the read of the large
# log_comment column across the window.
_QUERY_LOG_ROW_COLUMNS = """
                JSONExtractInt(log_comment, 'team_id') AS team_id,
                JSONExtractRaw(log_comment, 'query') AS query_json_raw,
                -- aliased away from the native `query_kind` column so the PREWHERE
                -- below binds to the column (Select/Insert/…), not this JSON kind
                -- (WebOverviewQuery/…); with prefer_column_name_to_alias=0 a name
                -- collision would resolve `query_kind = 'Select'` against the alias
                -- and silently select nothing.
                JSONExtractString(log_comment, 'query', 'kind') AS web_query_kind,
                JSONExtractString(log_comment, 'query_type') AS query_type,
                JSONExtractString(log_comment, 'kind') AS request_kind,
                JSONExtractString(log_comment, 'feature') AS feature,
                JSONExtractString(log_comment, 'trigger') AS trigger,
                query_id AS request_id"""
_QUERY_LOG_SOURCE = f"""
            FROM clusterAllReplicas(%(cluster)s, system.query_log)
            -- Filter the cheap native columns first so the big log_comment String
            -- is read only for surviving rows. is_initial_query alone drops roughly
            -- nine-tenths of the window (the rest are distributed subqueries), and
            -- query_kind excludes the warmer's own INSERT replays without a JSON
            -- parse — every warmable web query executes as a Select.
            PREWHERE
                type = 'QueryFinish'
                AND is_initial_query
                AND query_kind = 'Select'
            WHERE
                event_date >= toDate(now() - INTERVAL %(days)s DAY)
                AND event_time >= now() - INTERVAL %(days)s DAY
                -- cheap substring prefilter on the query's own kind before any
                -- JSON extraction; a superset of the kind filter below, false
                -- positives re-checked. A bare '%%Web%%' also matches user agents
                -- (AppleWebKit) and keeps most rows.
                AND log_comment LIKE '%%"kind":"{WARMABLE_QUERY_KIND_PREFIX}%%'"""
# trigger/feature exclusions keep the warmer's own replays (and every other
# background warmer) out of the demand counts. Otherwise a once-warmed shape
# keeps itself hot forever. Temporal-kind requests (batch/scheduled workflows)
# run web queries across nearly every team. Left in, they dominated the selection
# and filled the cap with shapes no dashboard reader ever loads.
_QUERY_LOG_DEMAND_FILTER = "trigger NOT IN %(background_triggers)s AND request_kind != %(excluded_request_kind)s"


def maybe_opt_into_lazy_precompute(query_json: dict) -> dict:
    """Opt a replayed query into the lazy precompute path.

    Replayed production shapes carry no per-query toggle (users only send one via
    the UI). Injecting an explicit `True` makes the warmer build precompute
    buckets regardless of the opt-in default in the runner's eligibility gate,
    while an explicit user `False` in the replayed shape is preserved. Whether a
    team may build buckets at all is decided by the runner's own gate — warming
    requests bypass the rollout flag there, so this injection needs no
    enablement check (flag evaluation is unreliable in Dagster anyway).
    """
    if query_json.get("kind") not in LAZY_PRECOMPUTE_QUERY_KINDS:
        return query_json
    if query_json.get("useWebAnalyticsPrecompute") is not None:
        return query_json
    return {**query_json, "useWebAnalyticsPrecompute": True}


# Warmed bucket depth. ~88% of web analytics requests fit inside 7 days but 93%
# fit inside 30 (-14d/-28d/-30d/month-start make up the difference); since
# per-day buckets are immutable and shared across date ranges, building 30 days
# once covers every narrower request at no recurring cost.
WARMING_EXPANDED_DATE_FROM = "-30d"

# Sub-30d presets that widen to WARMING_EXPANDED_DATE_FROM. Absolute dates and
# wider or point-in-time presets (mStart, all, yStart, -90d, …) are left
# untouched. Months/years are deliberately excluded: -1m can span 31 days, so
# expanding it would narrow it.
_SUB_30D_DATE_FROM_PRESETS = frozenset({"dStart", "-1dStart", "wStart", "-1wStart"})
_HOURS_PER_DAY = 24
_DAYS_PER_WEEK = 7

# Only -Nh/-Nd/-Nw have an exact, monotonic lookback (deeper strictly covers
# shallower), so only these are safe to rank when choosing how deep to warm a
# shape. mStart/-1m/absolute have variable or point-in-time spans — mStart is a
# single day early in the month — so ranking them as "deep" could shrink coverage.
_EXACT_LOOKBACK_DATE_FROM_RE = re.compile(r"^-(\d+)([hdw])$")


def _exact_lookback_days(date_from: str | None) -> int | None:
    """Days a -Nh/-Nd/-Nw range reaches back, or None for any other form.

    Hours round up: callers use this as "how many days of buckets cover the
    span", so flooring -721h to 30 would leave the oldest partial day cold.
    """
    match = _EXACT_LOOKBACK_DATE_FROM_RE.match(date_from or "")
    if not match:
        return None
    value, unit = int(match.group(1)), match.group(2)
    if unit == "h":
        return -(-value // _HOURS_PER_DAY)
    if unit == "w":
        return value * _DAYS_PER_WEEK
    return value


def _is_within_30_days(date_from: str | None) -> bool:
    if not date_from:
        return True  # unset falls back to the -7d default
    if date_from in _SUB_30D_DATE_FROM_PRESETS:
        return True
    days = _exact_lookback_days(date_from)
    return days is not None and days < 30


def deepen_to_widest_warmable_range(query_json: dict, observed_date_froms: list[str], max_days: int) -> dict:
    """Point a lazy-path replay at the deepest -Nd/-Nw/-Nh range its own demand
    covers, capped at max_days.

    Fragmentation grouping collapses every date-range variant of a shape into one
    replay, and the representative's own range is arbitrary. Since per-day buckets
    are immutable and shared, warming the deepest observed range once builds the
    buckets every narrower variant reuses — otherwise a shape whose deepest demand
    is -90d but whose representative is -7d only warms 30 days, and each -90d
    request cold-builds the 31-90d tail inline. Ranges past max_days can't be
    precomputed, so they're excluded.

    Deepening is confined to shapes the lazy path will serve, and only to
    open-ended ("to now") ranges. A raw-path shape must replay its faithful range
    — a deeper raw scan is background load the tenant never ran, and its demand
    was only counted at the shallow variant. And a fixed date_to can't be paired
    with another variant's date_from (normalization dropped which endpoints went
    together), so splicing one in could reverse or balloon the span. This mirrors
    maybe_expand_warming_date_range's gate; build_replay_runner applies both before
    the eligibility check and falls back to the untouched range for the raw path.
    """
    if query_json.get("kind") not in LAZY_PRECOMPUTE_QUERY_KINDS:
        return query_json
    if query_json.get("useWebAnalyticsPrecompute") is not True:
        return query_json
    date_range = query_json.get("dateRange") or {}
    if date_range.get("date_to"):
        return query_json
    depths = [
        (days, date_from)
        for date_from in observed_date_froms
        if (days := _exact_lookback_days(date_from)) is not None and days <= max_days
    ]
    if not depths:
        return query_json
    _, deepest = max(depths)
    return {**query_json, "dateRange": {**date_range, "date_from": deepest}}


def maybe_expand_warming_date_range(query_json: dict) -> dict:
    """Deepen a bucket-building replay's date range to WARMING_EXPANDED_DATE_FROM.

    Only date_from moves (earlier), so the built buckets are a strict superset of
    the requested range. Applies only to shapes on the precompute path: for an
    opted-out shape the replay's exact result-cache row is the whole value of
    warming it, so its range must stay faithful.
    """
    if query_json.get("kind") not in LAZY_PRECOMPUTE_QUERY_KINDS:
        return query_json
    if query_json.get("useWebAnalyticsPrecompute") is not True:
        return query_json
    date_range = query_json.get("dateRange") or {}
    if not _is_within_30_days(date_range.get("date_from")):
        return query_json
    return {**query_json, "dateRange": {**date_range, "date_from": WARMING_EXPANDED_DATE_FROM}}


# The canonical lazy replay drops every field the bucket namespace ignores —
# except the two it still needs: the opt-in flag (the eligibility gates read it)
# and the date range (canonicalized below rather than dropped).
_CANONICAL_REPLAY_DROPPED_FIELDS: frozenset[str] = SHAPE_CAP_KEY_IGNORED_QUERY_FIELDS - {
    "useWebAnalyticsPrecompute",
    "dateRange",
}

# The deepened lookback rounds UP to the next multiple of this step. Without it
# the replay's depth tracks the deepest variant in the rolling demand window
# exactly, so a -44d/-46d drift alone rotates the cache key. A step trades at
# most (step - 1) days of extra immutable-bucket depth for a key that only moves
# when demand genuinely crosses a step boundary.
_CANONICAL_LOOKBACK_STEP_DAYS = 15


def canonicalize_lazy_replay_json(query_json: dict) -> dict:
    """Collapse a lazy-path replay to its shape's canonical variant.

    The warm/cold + staleness discriminator is the replayed runner's result-cache
    key, but the replayed variant is the demand snapshot's most-requested RAW
    variant. Fields the bucket namespace ignores (compareFilter, limit, modifiers,
    …) and small drifts in the deepest observed lookback flip that variant on
    every snapshot rotation, rotating the cache key — the warmer then re-warms a
    shape whose buckets are already fresh. Measured before this: ~90% of the
    fleet re-warmed on every 6h rotation. Dropping the ignored fields and
    stepping the lookback makes the replay a pure function of the normalized
    shape, so the discriminator survives rotations.

    Confined to the lazy path, mirroring the deepen/expand gates: a raw replay's
    exact result-cache row is the whole value of warming it, so its variant must
    stay faithful. A bounded range (date_to) keeps its faithful span for the same
    reason deepening skips it, but still sheds the ignored fields.
    """
    if query_json.get("kind") not in LAZY_PRECOMPUTE_QUERY_KINDS:
        return query_json
    if query_json.get("useWebAnalyticsPrecompute") is not True:
        return query_json
    canonical = {k: v for k, v in query_json.items() if k not in _CANONICAL_REPLAY_DROPPED_FIELDS}
    date_range = canonical.get("dateRange") or {}
    if not date_range.get("date_to"):
        days = _exact_lookback_days(date_range.get("date_from"))
        if days:
            step = _CANONICAL_LOOKBACK_STEP_DAYS
            stepped = min(MAX_PRECOMPUTE_DAYS, ((days + step - 1) // step) * step)
            canonical["dateRange"] = {**date_range, "date_from": f"-{stepped}d"}
    return canonical


# Family-level eligibility dispatch, mirroring each runner's own lazy-path
# entry points (stats_table tries three families; a shape is lazy-served iff
# any accepts). Keyed by query kind — only LAZY_PRECOMPUTE_QUERY_KINDS appear.
_LAZY_FAMILY_CHECKS: dict[str, tuple] = {
    "WebOverviewQuery": (can_use_overview_lazy_precompute,),
    "WebStatsTableQuery": (
        can_use_paths_lazy_precompute,
        can_use_frustration_lazy_precompute,
        can_use_stats_lazy_precompute,
    ),
    "WebGoalsQuery": (can_use_goals_lazy_precompute,),
    "WebVitalsPathBreakdownQuery": (can_use_vitals_paths_lazy_precompute,),
}


def _is_lazy_eligible(runner: "QueryRunner", query_json: dict) -> bool:
    family_checks = _LAZY_FAMILY_CHECKS.get(query_json.get("kind", ""), ())
    return any(check(runner) for check in family_checks)


def build_replay_runner(
    team: Team, query_json: dict, observed_date_froms: list[str]
) -> tuple[Optional["QueryRunner"], dict, bool]:
    """Build the runner for a warming replay, deepening and widening the date
    range only for shapes the lazy path will actually serve. Returns (runner,
    replay json, lazy-eligible) — the caller holds raw-path replays to a higher
    demand bar.

    The per-query opt-in does not guarantee the lazy path: shapes the gates
    reject (conversion goals, sampling, unsupported breakdowns/metrics like
    bounce rate, …) execute on the raw path, where a deepened or widened replay
    would be a scan the tenant never ran — up to MAX_PRECOMPUTE_DAYS wide,
    background load outside their request throttles, mintable up to
    MAX_SHAPES_PER_TEAM per hour, and its demand was only ever counted at the
    shallow variant. Those shapes replay with their faithful original range
    instead. Eligibility is decided by the same per-family
    `can_use_lazy_precompute` dispatch the runner uses, so this
    check and execution can't disagree. Under the warming tag the enrollment
    gate is bypassed by design — building buckets for not-yet-enrolled teams is
    the warmer's purpose — so the decision rests on the shape itself.
    """
    # The lazy candidate: deepen to the widest range the shape's demand covers,
    # then widen a sub-30d range up to the standard warm depth. Both only ever
    # substitute ranges the shape's own demand (or the standard warm depth)
    # covers, so eligibility is decided on this json.
    eligible_json = maybe_expand_warming_date_range(
        deepen_to_widest_warmable_range(query_json, observed_date_froms, MAX_PRECOMPUTE_DAYS)
    )
    runner = get_query_runner_or_none(query=eligible_json, team=team, limit_context=LimitContext.QUERY_ASYNC)
    if runner is None:
        return None, eligible_json, False
    if not _is_lazy_eligible(runner, eligible_json):
        if eligible_json is query_json:
            return runner, query_json, False
        # Raw path: replay the faithful original range, never the deepened/widened one.
        return (
            get_query_runner_or_none(query=query_json, team=team, limit_context=LimitContext.QUERY_ASYNC),
            query_json,
            False,
        )
    # Only a proven-eligible replay collapses to the canonical variant:
    # canonicalizing before the check could manufacture eligibility — dropping
    # a rejected modifier, stepping a >90d lookback under the cap — and build
    # buckets the shape's real queries can never consume, on the lazy demand
    # floor instead of the raw one. Dropping namespace-ignored fields can only
    # relax the gate, so the canonical replay is re-checked and falls back to
    # the proven json if construction or the gate disagrees.
    lazy_json = canonicalize_lazy_replay_json(eligible_json)
    lazy_runner = get_query_runner_or_none(query=lazy_json, team=team, limit_context=LimitContext.QUERY_ASYNC)
    if lazy_runner is not None and _is_lazy_eligible(lazy_runner, lazy_json):
        return lazy_runner, lazy_json, True
    return runner, eligible_json, True


# Teams per Postgres round trip when validating preset ids. Keeps the IN lists to a
# size Postgres plans well while still being a handful of queries, not thousands.
_PRESET_VALIDATION_TEAM_CHUNK = 500


def _valid_preset_ids(ids_by_team: dict[int, set[str]]) -> set[tuple[int, str]]:
    """The (team_id, short_id) pairs that are real, live presets.

    ClickHouse only knows what clients claimed in their query tags, and that tag is
    client-supplied, so nothing downstream may act on an id until Postgres has confirmed
    it belongs to this team and is not deleted.
    """
    # WebAnalyticsFilterPreset is not on a fail-closed manager yet. If it ever is, this
    # call site is genuinely cross-team and becomes `.all_teams` — not `for_team`, which
    # is per-team and would turn one query into thousands.
    from products.web_analytics.backend.models.web_analytics_filter_preset import (  # noqa: PLC0415 — keeps the Django model off the Dagster code-location import path
        WebAnalyticsFilterPreset,
    )

    team_ids = sorted(ids_by_team)
    valid: set[tuple[int, str]] = set()
    for start in range(0, len(team_ids), _PRESET_VALIDATION_TEAM_CHUNK):
        chunk = team_ids[start : start + _PRESET_VALIDATION_TEAM_CHUNK]
        short_ids: set[str] = set()
        for team_id in chunk:
            short_ids |= ids_by_team[team_id]
        valid.update(
            WebAnalyticsFilterPreset.objects.filter(
                team_id__in=chunk, deleted=False, short_id__in=sorted(short_ids)
            ).values_list("team_id", "short_id")
        )
    return valid


def _apply_preset_lane(
    context: dagster.OpExecutionContext,
    rows: list[dict],
    minimum_query_count: int,
    rollout_percent: int = 0,
) -> list[dict]:
    """Validate the preset ids ClickHouse reported and hold the lane to its caps.

    Every row keeps only the preset ids Postgres vouches for. A row left with none is no
    longer a preset shape and falls back to the demand rules it was exempted from, which
    is what makes an invented id worthless. Surviving rows are then bounded per preset
    and per team, so no tenant can turn saved presets into unbounded background compute.
    """
    ids_by_team: dict[int, set[str]] = {}
    for row in rows:
        if row.get("preset_ids"):
            ids_by_team.setdefault(row["team_id"], set()).update(row["preset_ids"])
    claimed = sum(len(ids) for ids in ids_by_team.values())
    valid = _valid_preset_ids(ids_by_team) if ids_by_team else set()

    # Demand rank per (team, preset), used both to pick a team's 15 and to order shapes.
    # Epoch seconds rather than datetimes: ClickHouse hands back naive values here, but a
    # tz-aware one would make the comparison raise mid-selection.
    last_seen_by_preset: dict[tuple[int, str], float] = {}
    demand_by_preset: dict[tuple[int, str], int] = {}
    for row in rows:
        kept = [pid for pid in row.get("preset_ids") or [] if (row["team_id"], pid) in valid]
        row["preset_ids"] = kept
        # Popped, not kept: the selection is cached as JSON and a datetime would not
        # serialize. Its only use is the ranking below.
        last_seen = row.pop("preset_last_seen_at", None)
        last_seen_at = last_seen.timestamp() if isinstance(last_seen, datetime) else 0.0
        for pid in kept:
            key = (row["team_id"], pid)
            demand_by_preset[key] = demand_by_preset.get(key, 0) + row["query_count"]
            last_seen_by_preset[key] = max(last_seen_by_preset.get(key, 0.0), last_seen_at)

    # Which presets a team gets: most recently used first, demand breaking ties. Recency
    # comes from the scan rather than the model's last_modified_at, which is a
    # modification time — renaming a preset nobody opens must not outrank a daily one.
    kept_presets: set[tuple[int, str]] = set()
    presets_by_team: dict[int, list[str]] = {}
    for team_id, preset_id in demand_by_preset:
        presets_by_team.setdefault(team_id, []).append(preset_id)
    for team_id, preset_ids in presets_by_team.items():
        preset_ids.sort(
            key=lambda pid: (last_seen_by_preset[(team_id, pid)], demand_by_preset[(team_id, pid)]), reverse=True
        )
        kept_presets.update((team_id, pid) for pid in preset_ids[:PRESET_LANE_MAX_PRESETS_PER_TEAM])
    presets_dropped_over_cap = len(demand_by_preset) - len(kept_presets)

    # Hottest shapes first, so every cap below truncates the tail rather than an
    # arbitrary slice.
    ordered = sorted(rows, key=lambda row: row["query_count"], reverse=True)

    shapes_per_preset: dict[tuple[int, str], int] = {}
    shapes_per_team: dict[int, int] = {}
    demand_shapes_per_team: dict[int, int] = {}
    selected: list[dict] = []
    for row in ordered:
        team_id = row["team_id"]
        attributed = [pid for pid in row["preset_ids"] if (team_id, pid) in kept_presets]
        attributed = [
            pid for pid in attributed if shapes_per_preset.get((team_id, pid), 0) < PRESET_LANE_MAX_SHAPES_PER_PRESET
        ]
        if attributed and shapes_per_team.get(team_id, 0) < PRESET_LANE_MAX_SHAPES_PER_TEAM:
            # One row can serve several presets but is warmed once, so it counts against
            # each preset's budget and once against the team's.
            for pid in attributed:
                shapes_per_preset[(team_id, pid)] = shapes_per_preset.get((team_id, pid), 0) + 1
            shapes_per_team[team_id] = shapes_per_team.get(team_id, 0) + 1
            row["preset_ids"] = attributed
            selected.append(row)
            continue
        # Not (or no longer) a preset shape: it has to earn its place on demand alone,
        # against the same floor and per-team cap as everything else.
        row["preset_ids"] = []
        below_floor = row["query_count"] < minimum_query_count and arm_for(team_id, rollout_percent) == "current"
        if below_floor or demand_shapes_per_team.get(team_id, 0) >= MAX_SHAPES_PER_TEAM:
            continue
        demand_shapes_per_team[team_id] = demand_shapes_per_team.get(team_id, 0) + 1
        selected.append(row)

    context.log.info(
        f"Preset lane: {len(kept_presets)} presets across {len(shapes_per_team)} teams, "
        f"{sum(shapes_per_team.values())} shapes "
        f"({claimed - len(valid)} claimed ids invalid, {presets_dropped_over_cap} presets over the per-team cap)"
    )
    logger.info(
        "web_analytics_warming_preset_lane",
        presets_selected=len(kept_presets),
        preset_teams=len(shapes_per_team),
        preset_shapes=sum(shapes_per_team.values()),
        presets_invalid=claimed - len(valid),
        presets_dropped_over_cap=presets_dropped_over_cap,
    )
    return selected


def queries_to_keep_fresh(
    context: dagster.OpExecutionContext,
    days: int = 2,
    minimum_query_count: int = 2,
    max_shapes: int = 40000,
    preset_lane: bool = False,
    rollout_percent: int = 0,
) -> list[dict]:
    """Fleet-wide demand selection: every (team, query shape) with at least
    `minimum_query_count` runs in the window, hottest first, capped at
    `max_shapes`.

    The audience is implicit — any team with a hot shape is active on web
    analytics and benefits from warming. One batched query replaces the previous
    per-team loop, which could not scale past a handful of teams.

    With `preset_lane`, shapes run under a saved filter preset are also selected,
    below the demand floor and in their own per-team budget — see
    `_apply_preset_lane`, which enforces the lane's caps once Postgres has said
    which of the tagged preset ids are real.
    """
    context.log.info(
        f"Selecting fleet-wide web analytics queries with >= {minimum_query_count} runs "
        f"in the last {days} days (cap {max_shapes} shapes, preset lane {'on' if preset_lane else 'off'})."
    )

    # Selection reads query_log_archive, which holds every query chain in the
    # window with the log_comment tags as typed columns. A scan of
    # system.query_log over the same window must read the large log_comment
    # column for every row, which can run past max_execution_time. The preset
    # lane needs the preset_id tag, which only system.query_log keeps, so that
    # path still scans it. (metrics_query_log_mv only looks usable — its DDL in
    # posthog/models/query_metrics/sql.py was never migrated, the table does not
    # exist in production.) Demand is grouped by the NORMALIZED shape — the query
    # JSON with the range-varying and non-shape fields stripped
    # (SHAPE_CAP_KEY_IGNORED_QUERY_FIELDS: dateRange, compareFilter, limit, …) —
    # which is the same set the precompute bucket namespace collapses to, so one
    # warmed bucket serves every date-range variant of a shape. Grouping by
    # the raw JSON instead fragmented a shape queried across many date ranges into
    # many sub-threshold entries that never cleared min-count, even though warming
    # it once would serve them all; the largest, most date-varied teams were the
    # worst hit. The representative to replay is the most-demanded variant (argMax
    # below); its range is then deepened to the widest the shape actually needs
    # (its distinct ranges come back in observed_date_froms). Demand is counted as
    # distinct query ids so duplicated log rows for one request can't inflate it.
    # The per-shape hash is
    # cityHash64 of the group key rather than normalizedQueryHash(query), which
    # would read the full `query` SQL-text column — the largest in query_log —
    # across the whole window purely for a logging id.
    #
    # The system.query_log scan spans the whole WEB_ANALYTICS_WARMING_DAYS window
    # fleet-wide, which exceeds the default max_bytes_to_read, so the cap is raised to
    # _SELECTION_MAX_BYTES_TO_READ — a finite value, not 0, so the ClickHouse
    # kill switch's overload byte cap still clamps it (min(kill_switch_cap, ours))
    # and the giant scan is refused rather than piled on during an overload. The
    # run is also bounded by max_execution_time and by the demand-selection cache
    # upstream, so this heavy scan happens on the cache TTL cadence, not every run.
    #
    # Each source excludes background replays its own way (see
    # _ARCHIVE_DEMAND_FILTER and _QUERY_LOG_DEMAND_FILTER). LIKE literals
    # are %%-escaped because clickhouse_driver %-formats the query when params are
    # passed.
    # The preset lane's SQL is spliced in rather than always present, so with the lane off
    # the scan does no extra JSON extraction, carries no extra aggregate state, and keeps
    # the original HAVING — the kill switch costs the fleet nothing. Every fragment is
    # built from module-level constants, so the nosemgrep rationale below still holds.
    if preset_lane:
        preset_row_columns = ", JSONExtractString(log_comment, 'preset_id') AS preset_id, event_time"
        preset_variant_columns = (
            f", groupUniqArrayIf({PRESET_LANE_MAX_IDS_PER_SHAPE})"
            f"(preset_id, preset_id != '' AND length(preset_id) <= {PRESET_ID_MAX_LENGTH}) AS variant_preset_ids"
            ", maxIf(event_time, preset_id != '') AS variant_preset_last_seen"
        )
        preset_outer_columns = (
            # Bounded aggregate, not arrayDistinct(arrayFlatten(groupArray(...))): ignored-field
            # variants each carry up to the per-variant cap of ids, so an unbounded outer merge
            # would let one shape accumulate an attacker-sized id array (aggregate state included)
            # before Postgres validation ever sees it.
            f", groupUniqArrayArray({PRESET_LANE_MAX_IDS_PER_SHAPE})(variant_preset_ids) AS preset_ids"
            ", max(variant_preset_last_seen) AS preset_last_seen_at"
            # Whether the representative variant itself ran under a preset. The raw replay
            # floor keys on this, not on shape-level tagging: raw replays aren't shared
            # across variants, so a tagged sibling must not lower the bar for an untagged
            # representative.
            ", argMax(notEmpty(variant_preset_ids), variant_count) AS representative_preset_tagged"
            # Priority is capped at the lane's own per-team budget so tagged rows beyond it
            # (or with invented ids Postgres will reject later) compete on demand terms
            # instead of evicting a team's real hot shapes before validation can run.
            ", notEmpty(preset_ids)"
            " AND row_number() OVER (PARTITION BY team_id, notEmpty(preset_ids) ORDER BY query_count DESC)"
            f" <= {PRESET_LANE_MAX_SHAPES_PER_TEAM} AS preset_priority"
        )
        # A preset shape is kept whatever its demand — that is the point of the lane —
        # and, up to the lane's per-team budget, sorted ahead of the demand lane so
        # neither LIMIT can crowd it out. The per-team LIMIT is widened by the lane's
        # own budget so the demand lane keeps its full MAX_SHAPES_PER_TEAM slots.
        preset_having = "query_count >= %(minimum_query_count)s OR notEmpty(preset_ids)"
        preset_order_by = "preset_priority DESC, "
        max_shapes_per_team = MAX_SHAPES_PER_TEAM + PRESET_LANE_MAX_SHAPES_PER_TEAM
    else:
        preset_row_columns = ""
        preset_variant_columns = ""
        preset_outer_columns = ""
        preset_having = "query_count >= %(minimum_query_count)s"
        preset_order_by = ""
        max_shapes_per_team = MAX_SHAPES_PER_TEAM

    having = (
        f"({preset_having}) OR modulo(team_id, 100) < %(predictive_rollout_percent)s"
        if rollout_percent > 0
        else preset_having
    )

    if preset_lane:
        row_columns, source, demand_filter = _QUERY_LOG_ROW_COLUMNS, _QUERY_LOG_SOURCE, _QUERY_LOG_DEMAND_FILTER
    else:
        row_columns, source, demand_filter = _ARCHIVE_ROW_COLUMNS, _ARCHIVE_SOURCE, _ARCHIVE_DEMAND_FILTER

    # nosemgrep: clickhouse-fstring-param-audit (interpolations are module-level constants from hardcoded tuples, not user input; everything dynamic is parameterized)
    results = sync_execute(
        f"""
        SELECT
            team_id,
            -- Representative = the shape's most-requested exact variant (its real
            -- date range, modifiers, …). Picking the mode rather than an arbitrary
            -- any() keeps a rare ineligible variant — an all-time range, a UUID
            -- join mode requested once — from being the one that gets replayed.
            argMax(query_json_raw, variant_count) AS representative_query_json,
            -- Summed across variants so date/compare variants of one lazy shape
            -- combine to clear the selection floor: one shared bucket serves them.
            sum(variant_count) AS query_count,
            -- The representative variant's OWN demand. The raw (ineligible) replay
            -- path gates on this, not the sum, so an expensive variant can't
            -- inherit a popular sibling's demand — raw replays aren't shared, so
            -- each stale hour re-runs a full live query.
            max(variant_count) AS representative_query_count,
            cityHash64(normalized_shape) AS normalized_query_hash,
            -- The distinct date ranges this shape was queried at, read from each
            -- variant's own JSON. The representative's range is arbitrary after
            -- normalization, so the warmer deepens it to the widest of these
            -- (see deepen_to_widest_warmable_range).
            groupUniqArray(JSONExtractString(query_json_raw, 'dateRange', 'date_from')) AS observed_date_froms
            {preset_outer_columns}
        FROM (
            SELECT
                team_id,
                normalized_shape,
                query_json_raw,
                uniqExact(request_id) AS variant_count
                {preset_variant_columns}
            FROM (
            SELECT
                -- The shape key: every top-level query field except the range-
                -- varying / non-shape ones the precompute namespace ignores, so
                -- date-range and compare variants of one shape group together
                -- (char(31)/char(30) are control-char separators that can't occur
                -- in JSON keys). Sorted so field order in the payload is irrelevant.
                arrayStringConcat(
                    arraySort(arrayMap(
                        kv -> concat(kv.1, char(31), kv.2),
                        arrayFilter(
                            kv -> NOT has(%(shape_ignored_fields)s, kv.1),
                            JSONExtractKeysAndValuesRaw(query_json_raw)
                        )
                    )),
                    char(30)
                ) AS normalized_shape,
                {row_columns}
                {preset_row_columns}
            {source}
        ) AS sub
        WHERE
            team_id != 0
            AND query_json_raw != ''
            AND startsWith(web_query_kind, %(kind_prefix)s)
            AND web_query_kind NOT IN %(unwarmable_kinds)s
            AND NOT ({_INTERNAL_QUERY_TYPE_FILTER})
            AND feature != %(cache_warmup_feature)s
            -- Demand should reflect real product usage, not background query
            -- traffic.
            AND {demand_filter}
            GROUP BY
                team_id,
                normalized_shape,
                query_json_raw
        ) AS variants
        GROUP BY
            team_id,
            normalized_shape
        HAVING {having}
        ORDER BY
            {preset_order_by}query_count DESC
        LIMIT %(max_shapes_per_team)s BY team_id
        LIMIT %(max_shapes)s
        """,
        {
            "cluster": CLICKHOUSE_CLUSTER,
            "days": days,
            "minimum_query_count": minimum_query_count,
            "max_shapes": max_shapes,
            "max_shapes_per_team": max_shapes_per_team,
            "predictive_rollout_percent": rollout_percent,
            "shape_ignored_fields": sorted(SHAPE_CAP_KEY_IGNORED_QUERY_FIELDS),
            "kind_prefix": WARMABLE_QUERY_KIND_PREFIX,
            "unwarmable_kinds": UNWARMABLE_QUERY_KINDS,
            "background_triggers": tuple(BACKGROUND_WARMING_TRIGGERS | SHARED_BACKGROUND_WARMING_TRIGGERS),
            "cache_warmup_feature": Feature.CACHE_WARMUP.value,
            "excluded_request_kind": EXCLUDED_REQUEST_KIND,
            "demand_request_kind": DEMAND_REQUEST_KIND,
            "async_query_task_kind": ASYNC_QUERY_TASK_KIND,
            "async_query_task_id": ASYNC_QUERY_TASK_ID,
        },
        settings={"max_bytes_to_read": _SELECTION_MAX_BYTES_TO_READ, "max_execution_time": 600},
    )

    rows = [
        {
            "team_id": result[0],
            # Faithful representative range — deepening happens in
            # build_replay_runner, gated on lazy eligibility, off the raw path.
            "query_json": json.loads(result[1]),
            "query_count": result[2],
            "representative_query_count": result[3],
            "normalized_query_hash": result[4],
            "observed_date_froms": result[5],
            # Preset ids ClickHouse saw on this shape, still unvalidated. Absent
            # entirely when the lane is off, so downstream code can key on the field.
            **(
                {
                    "preset_ids": list(result[6]),
                    "preset_last_seen_at": result[7],
                    "representative_preset_tagged": bool(result[8]),
                }
                if preset_lane
                else {}
            ),
        }
        for result in results
    ]
    if preset_lane:
        rows = _apply_preset_lane(context, rows, minimum_query_count, rollout_percent)
    return rows


# The demand selection scans the whole lookback window fleet-wide, so its result is
# cached in Redis and shared across warming runs: the hourly warmer replays the
# cached shape list and the scan only re-runs once the cache expires
# (WEB_ANALYTICS_WARMING_SELECTION_TTL_SECONDS). This is what lets the lookback
# window grow to weeks without multiplying the scan by the warming cadence.
#
# The payload is stored in object storage rather than Redis: at the default cap
# it is already ~34 MiB uncompressed (~890 bytes per shape × max_shapes) and
# grows linearly as max_shapes is raised for coverage, which is a poor fit for a
# single Redis value. The cached blob embeds the selection parameters and a
# timestamp so a settings change or an entry older than the TTL is treated as a
# miss — object storage has no per-key expiry of its own.
#
# The vN suffix versions the selection *logic*: the cache only validates the
# settings params (days/min/max/preset lane), not the query itself, so a change to
# the selection query (new filter, different grouping) would otherwise keep replaying
# a stale blob written by the old logic until its TTL expired. Bump the version
# whenever the selection query changes so the new logic takes effect on deploy.
_WARMABLE_QUERIES_STORAGE_KEY = "web_analytics/warmable_queries/v8.json.gz"


def _read_cached_warmable_queries(
    days: int,
    minimum_query_count: int,
    max_shapes: int,
    preset_lane: bool,
    rollout_percent: int,
    ttl_seconds: int,
) -> Optional[list[dict]]:
    # Fail open: any storage, decode, or unexpected-payload problem is treated as
    # a miss so warming falls back to a fresh scan rather than erroring. The field
    # access stays inside the try so a decodable-but-malformed blob (wrong shape,
    # bad field type) misses rather than crashing the hourly run.
    try:
        raw = object_storage.read_bytes(_WARMABLE_QUERIES_STORAGE_KEY, missing_ok=True)
        if raw is None:
            return None
        payload = json.loads(gzip.decompress(raw))
        params_match = (
            payload["days"],
            payload["minimum_query_count"],
            payload["max_shapes"],
            # Part of the key so flipping the preset lane off drops preset shapes on the
            # next run rather than at the end of the TTL — otherwise the kill switch is
            # cosmetic for up to six hours.
            payload["preset_lane"],
            payload["predictive_rollout_percent"],
        ) == (days, minimum_query_count, max_shapes, preset_lane, rollout_percent)
        is_fresh = time.time() - payload["generated_at"] < ttl_seconds
        if not params_match or not is_fresh:
            return None
        return payload["queries"]
    except Exception:
        logger.warning("web_analytics_warming_cache_read_failed", exc_info=True)
        return None


def _write_cached_warmable_queries(
    days: int,
    minimum_query_count: int,
    max_shapes: int,
    preset_lane: bool,
    rollout_percent: int,
    queries: list[dict],
) -> None:
    payload = {
        "days": days,
        "minimum_query_count": minimum_query_count,
        "max_shapes": max_shapes,
        "preset_lane": preset_lane,
        "predictive_rollout_percent": rollout_percent,
        "generated_at": time.time(),
        "queries": queries,
    }
    try:
        object_storage.write(_WARMABLE_QUERIES_STORAGE_KEY, gzip.compress(json.dumps(payload).encode()))
    except Exception:
        logger.warning("web_analytics_warming_cache_write_failed", exc_info=True)


def _summarize_preset_lane(queries: list[dict]) -> dict[str, int]:
    """Shape counts for the preset lane, recomputed from the selection so the numbers
    are the same whether it was scanned this run or read back from the cache."""
    preset_shapes = [q for q in queries if q.get("preset_ids")]
    presets = {(q["team_id"], pid) for q in preset_shapes for pid in q["preset_ids"]}
    return {
        "preset_shape_count": len(preset_shapes),
        "preset_team_count": len({q["team_id"] for q in preset_shapes}),
        "presets_selected": len(presets),
    }


@dagster.op
def publish_volume_floor_op(context: dagster.OpExecutionContext) -> bool:
    """Refresh the above-floor team set the shared eligibility gate reads.

    The count reads only the timestamp column over a 7-day window on the
    OFFLINE workload; publishing before selection means this hour's warming
    pass and all reads share one fresh floor. Fail-open by design: on any
    error the previous set (or its expiry) governs and warming proceeds.
    """
    floor = settings.WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS
    if floor <= 0:
        context.log.info("Volume floor disabled (WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS <= 0).")
        return True
    try:
        # Scan down to the exit floor (half the entry floor) so hysteresis has
        # the candidates it needs: existing members stay until they fall below
        # the exit floor instead of flapping around the entry threshold.
        exit_floor = max(1, floor // 2)
        with tags_context(
            feature=Feature.CACHE_WARMUP,
            trigger="webAnalyticsQueryWarming",
            product=Product.WEB_ANALYTICS,
            query_type="web_cache_warming_volume_floor",
        ):
            rows = sync_execute(
                """
                SELECT team_id, count() AS ev7d
                FROM events
                WHERE timestamp > now() - INTERVAL 7 DAY AND timestamp < now()
                GROUP BY team_id
                HAVING ev7d >= %(exit_floor)s
                """,
                {"exit_floor": exit_floor},
                workload=Workload.OFFLINE,
                # Bound the fleet scan like the shape-selection query: a marks-only
                # count still reads the timestamp column across every team, so cap it
                # rather than let a plan regression drain offline capacity to timeout.
                settings={"max_bytes_to_read": _SELECTION_MAX_BYTES_TO_READ, "max_execution_time": 300},
            )
        above_floor = [int(r[0]) for r in rows if int(r[1]) >= floor]
        above_exit_floor = [int(r[0]) for r in rows]
        if not above_floor:
            # On any real fleet an empty result means the scan broke, not that
            # every team shrank below the floor at once. Skip the publish so
            # the previous set (or its 48h expiry, which fails open) governs.
            context.log.error("Volume floor scan returned no teams; skipping publish (previous set governs).")
            return True
        publish_volume_floor_teams(above_floor, above_exit_floor=above_exit_floor)
        context.log.info(
            f"Published {len(above_floor)} teams at/above the {floor}-events/7d precompute floor "
            f"(hysteresis band down to {exit_floor})."
        )
    except Exception:
        context.log.exception("Volume floor refresh failed; readers keep the previous set (fail-open).")
    return True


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


@dagster.op
def get_warmable_queries_op(context: dagster.OpExecutionContext, floor_published: bool = True) -> list[dict]:
    days = get_instance_setting("WEB_ANALYTICS_WARMING_DAYS")
    minimum_query_count = get_instance_setting("WEB_ANALYTICS_WARMING_MIN_QUERY_COUNT")
    max_shapes = get_instance_setting("WEB_ANALYTICS_WARMING_MAX_SHAPES")
    ttl_seconds = get_instance_setting("WEB_ANALYTICS_WARMING_SELECTION_TTL_SECONDS")
    preset_lane = bool(get_instance_setting("WEB_ANALYTICS_WARMING_PRESET_LANE_ENABLED"))

    rollout_percent = predictive_rollout_percent()

    queries = _read_cached_warmable_queries(
        days, minimum_query_count, max_shapes, preset_lane, rollout_percent, ttl_seconds
    )
    from_cache = queries is not None
    if queries is None:
        queries = queries_to_keep_fresh(
            context,
            days=days,
            minimum_query_count=minimum_query_count,
            max_shapes=max_shapes,
            preset_lane=preset_lane,
            rollout_percent=rollout_percent,
        )
        _write_cached_warmable_queries(days, minimum_query_count, max_shapes, preset_lane, rollout_percent, queries)

    # `selection_cap_reached` reflects the selection query alone: sticky entries
    # are appended below and floor-dropped shapes still consumed cap slots, so
    # neither must read as the selection hitting its LIMIT.
    selection_cap_reached = len(queries) >= max_shapes

    # Union in shapes that check-missed twice since the selection was cached:
    # they are proven lazy-eligible (recorded from inside the lazy gate) and
    # their teams have repeat demand right now, so waiting for the selection
    # blob's TTL leaves them re-missing for hours. No dedupe against the
    # selection here — the warm pass already dedupes replays by (team_id, cache
    # key), so an overlap costs one `skipped_duplicate`, not a double build.
    # `representative_query_count=1` keeps any shape whose eligibility has since
    # changed under the raw-replay demand bar, so stickiness can never mint raw
    # background scans.
    sticky = get_sticky_warm_shapes()
    # Cap sticky contributions per team with the same bound the demand
    # selection's `LIMIT ... BY team_id` uses. The two caps stack — a team can
    # contribute up to MAX_SHAPES_PER_TEAM sticky shapes on top of its
    # selection shapes — but each side is bounded, so one tenant filling the
    # shared sticky set can't crowd the fleet-wide warm pass.
    sticky_per_team: defaultdict[int, int] = defaultdict(int)
    sticky_added = 0
    for entry in sticky:
        team_id = entry["team_id"]
        if sticky_per_team[team_id] >= MAX_SHAPES_PER_TEAM:
            continue
        sticky_per_team[team_id] += 1
        query_json = entry.get("query") or {}
        date_from = (query_json.get("dateRange") or {}).get("date_from")
        queries.append(
            {
                "team_id": team_id,
                "query_json": query_json,
                "query_count": 1,
                "representative_query_count": 1,
                # Stable per-shape int for the staleness jitter, derived the same
                # way selection derives it — from the payload content.
                "normalized_query_hash": zlib.crc32(json.dumps(query_json, sort_keys=True).encode()),
                "observed_date_froms": [date_from] if date_from else [],
            }
        )
        sticky_added += 1
    if sticky_added:
        context.log.info(f"Unioned {sticky_added} sticky check-miss shapes into the warm pass")

    # The floor is enforced here, per replay, not in the selection SQL: keeping the
    # cached selection floor-agnostic means a team that grows above the floor is
    # warmed on the next pass, rather than waiting for the selection blob's TTL to
    # lapse. It applies to sticky-unioned shapes too, so a below-floor team can't
    # be warmed through the sticky path. A fresh `is_team_above_volume_floor`
    # verdict (60s-cached) applies each pass.
    pre_floor_count = len(queries)
    queries = [q for q in queries if is_team_above_volume_floor(int(q["team_id"]))]
    floor_dropped = pre_floor_count - len(queries)
    # Preset stats reflect the shapes actually warmed, so count them after the floor.
    preset_stats = _summarize_preset_lane(queries)

    team_count = len({q["team_id"] for q in queries})
    WARMING_SHAPES_SELECTED_GAUGE.set(len(queries))
    WARMING_PRESET_SHAPES_SELECTED_GAUGE.set(preset_stats["preset_shape_count"])
    WARMING_PRESETS_SELECTED_GAUGE.set(preset_stats["presets_selected"])
    source = "cached" if from_cache else "freshly selected"
    context.log.info(
        f"Warming {len(queries)} {source} hot query shapes across {team_count} teams "
        f"({preset_stats['preset_shape_count']} from saved presets)"
        + (
            f" (volume floor dropped {floor_dropped} shapes under "
            f"{settings.WEB_ANALYTICS_PRECOMPUTE_MIN_WEEKLY_EVENTS} events/7d)"
            if floor_dropped
            else ""
        )
    )
    predictive_queries = [q for q in queries if arm_for(int(q["team_id"]), rollout_percent) == "predictive"]
    predictive_team_count = len({q["team_id"] for q in predictive_queries})
    context.log.info(
        f"Predictive warming rollout at {rollout_percent}%: {len(predictive_queries)} shapes across "
        f"{predictive_team_count} teams are in the predictive arm"
    )
    context.add_output_metadata(
        {
            "query_count": len(queries),
            "team_count": team_count,
            "predictive_rollout_percent": rollout_percent,
            "predictive_query_count": len(predictive_queries),
            "predictive_team_count": predictive_team_count,
            "sticky_count": len(sticky),
            "sticky_added": sticky_added,
            "floor_dropped": floor_dropped,
            "cap_reached": selection_cap_reached,
            "from_cache": from_cache,
            "preset_lane_enabled": preset_lane,
            **preset_stats,
        }
    )
    return queries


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
PRESET_LANE_MAX_RAW_SHAPES_PER_TEAM = PRESET_LANE_MAX_SHAPES_PER_PRESET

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


class WarmQueriesConfig(dagster.Config):
    """Launchpad knobs for targeted warming runs. The hourly schedule sets only
    `release_window_seconds` and keeps the other defaults; a manual launch can
    scope a run.

    The concurrent-run guard makes launches of this job mutually exclusive with
    the hourly schedule, so bound a manual backfill with `limit` — an unbounded
    cold backfill can run for hours and starve the hourly refresh the whole time.
    """

    # full: warm everything selected (schedule default). refresh: only shapes
    # already warmed once (cache entry exists) — cheap freshness pass, no cold
    # builds. backfill: only never-warmed shapes (no cache entry) — coverage
    # expansion without re-touching the warm set.
    mode: str = "full"
    # Restrict to specific teams (empty = all selected teams).
    team_ids: list[int] = []
    # Process at most this many shapes, hottest first (0 = no limit).
    limit: int = 0
    # Spread the teams' start times over this many seconds (0 = start every team at once).
    # Capped at the hourly window because a window near the stall timeout can leave a
    # shard with only waiting workers, and the stall guard then kills a healthy pass.
    release_window_seconds: int = Field(default=0, ge=0, le=WARMING_RELEASE_WINDOW_SECONDS)


def _scope_queries(config: WarmQueriesConfig, queries: list[dict]) -> tuple[str, list[dict]]:
    if config.mode not in ("full", "refresh", "backfill"):
        raise ValueError(f"Unknown warming mode {config.mode!r} (expected full, refresh, or backfill)")
    if config.team_ids:
        wanted = set(config.team_ids)
        queries = [q for q in queries if q["team_id"] in wanted]
    if config.limit > 0:
        queries = queries[: config.limit]
    return config.mode, queries


@dagster.op(retry_policy=cache_warming_retry_policy)
def warm_queries_op(context: dagster.OpExecutionContext, config: WarmQueriesConfig, queries: list[dict]) -> None:
    mode, queries = _scope_queries(config, queries)
    context.add_output_metadata(
        _warm_queries(context, mode, queries, release_window=timedelta(seconds=config.release_window_seconds))
    )


def split_warmable_queries(config: WarmQueriesConfig, queries: list[dict]) -> list[dict]:
    """Scope the selection and split it into team-disjoint shards.

    Each shard runs in its own process with its own GIL. HogQL compilation is
    CPU-bound Python, so threads inside one process serialize on the
    interpreter; real parallelism needs processes. Sharding by team keeps every
    potential duplicate cache key inside one shard (the dedupe set is keyed on
    (team_id, cache_key)), so no cross-process coordination is needed.
    """
    mode, queries = _scope_queries(config, queries)
    shards_setting = get_instance_setting("WEB_ANALYTICS_WARMING_SHARDS")
    # `if None` rather than `or`: an explicit 0 must clamp to the documented
    # minimum of one shard, not silently fall back to the default of eight.
    shards = min(16, max(1, WARMING_SHARDS if shards_setting is None else shards_setting))
    buckets: dict[int, list[dict]] = {}
    for query_info in queries:
        buckets.setdefault(query_info["team_id"] % shards, []).append(query_info)
    return [
        {"mode": mode, "queries": buckets[shard_index], "release_window_seconds": config.release_window_seconds}
        for shard_index in sorted(buckets)
    ]


def _warm_shard(shard: dict) -> dict[str, Any]:
    context = ProcessLogContext(log=logging.getLogger(__name__))
    return _warm_queries(
        context, shard["mode"], shard["queries"], release_window=timedelta(seconds=shard["release_window_seconds"])
    )


def _merge_shard_metadata(results: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for result in results:
        for key, value in result.items():
            merged[key] = merged.get(key, 0) + value if isinstance(value, int) else value
    return merged


@dagster.op(retry_policy=cache_warming_retry_policy)
def warm_query_shards_op(context: dagster.OpExecutionContext, config: WarmQueriesConfig, queries: list[dict]) -> None:
    """Warm the selection with one process per team-disjoint shard, all inside this one op.

    Dagster+ bills each op execution, so the shards run as processes here rather than as one mapped op
    per shard. A failed shard fails the op only after every other shard finishes, and a retry warms the
    whole selection again, where shapes already warm come back as skipped.
    """
    shards = split_warmable_queries(config, queries)
    shape_count = sum(len(shard["queries"]) for shard in shards)
    context.log.info(f"Split {shape_count} shapes into {len(shards)} shards (mode={config.mode})")
    context.add_output_metadata(_merge_shard_metadata(run_in_processes(_warm_shard, shards)))


def _warm_queries(
    context: LogContext, mode: str, queries: list[dict], release_window: timedelta = timedelta(0)
) -> dict[str, Any]:
    team_ids = {q["team_id"] for q in queries}
    teams: dict[int, Team] = {t.pk: t for t in Team.objects.filter(pk__in=team_ids)}
    missing_teams = team_ids - teams.keys()
    if missing_teams:
        context.log.warning(f"{len(missing_teams)} teams not found, skipping their shapes")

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
            log = logger.warning if seconds >= WARMING_SLOW_SHAPE_SECONDS else logger.info
            log(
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
            tag_queries(team_id=team.pk, trigger="webAnalyticsQueryWarming", feature=Feature.CACHE_WARMUP)

            query_json = maybe_opt_into_lazy_precompute(query_json)

            # None only for kinds without a get_query_runner branch — the backstop
            # for runnerless kinds the selection doesn't know to exclude yet.
            # Validation errors on supported kinds still raise into the failure path.
            runner, query_json, lazy_eligible = build_replay_runner(
                team, query_json, query_info.get("observed_date_froms", [])
            )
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
            # Module logger, not context.log: Dagster's log manager isn't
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
    context.log.info(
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
        # context.log here safe, unlike the worker-thread logging inside _warm_one.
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
                # Non-retryable: the op's retry policy would reset the clock and
                # hold the schedule slot for another full deadline per attempt;
                # the next scheduled run resumes incrementally instead.
                raise dagster.Failure(
                    f"Warming pass still running after {WARMING_PASS_DEADLINE_SECONDS // 3600}h with "
                    f"{len(pending)} shapes left ({processed}/{total} processed) — failing the pass so "
                    f"the next scheduled run takes over instead of holding the schedule slot",
                    allow_retries=False,
                )
            if not done:
                empty_waits += 1
                # Queued work beyond the in-flight set means threads should be
                # turning over constantly — one silent window is definitive. A
                # quiet tail gets WARMING_TAIL_STALL_WINDOWS before the same
                # verdict, so a single slow straggler isn't killed but a fully
                # wedged tail cannot spin forever.
                if len(pending) > concurrency or empty_waits >= WARMING_TAIL_STALL_WINDOWS:
                    context.log.error(
                        f"No shape completed in {empty_waits * WARMING_STALL_TIMEOUT_SECONDS}s with {len(pending)} "
                        f"shapes pending — presuming worker threads wedged on dead connections; exiting so the "
                        f"step fails and the next scheduled run takes over"
                    )
                    pool.shutdown(wait=False, cancel_futures=True)
                    # Blocked pool threads are non-daemon: a raise would still hang
                    # at interpreter shutdown joining them. Hard exit is the only
                    # way out of a wedged process; Dagster records a step failure.
                    os._exit(1)
                context.log.warning(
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
                context.log.info(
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
                context.log.error(  # noqa: TRY400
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
    context.log.info(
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


@dagster.op
def report_warming_plan_op(context: dagster.OpExecutionContext, queries: list[dict]) -> None:
    """Dry-run reporter: summarize what the warmer WOULD warm — team count, total
    query shapes, and the per-team distribution — without running (or
    precomputing) anything.

    Reuses the real selection op, so the counts reflect exactly what a live run
    at the current settings would touch.
    """
    shapes_per_team: dict[int, int] = {}
    for q in queries:
        shapes_per_team[q["team_id"]] = shapes_per_team.get(q["team_id"], 0) + 1
    per_team = sorted(shapes_per_team.items(), key=lambda x: -x[1])
    shape_counts = [c for _, c in per_team]
    total_underlying_requests = sum(q["query_count"] for q in queries)
    median_shapes = statistics.median(shape_counts) if shape_counts else 0

    preset_stats = _summarize_preset_lane(queries)

    context.log.info(
        f"DRY RUN — would warm {len(queries)} query shapes across {len(per_team)} teams "
        f"(~{total_underlying_requests} underlying requests over the warming window). "
        f"Of those, {preset_stats['preset_shape_count']} shapes come from "
        f"{preset_stats['presets_selected']} saved presets across {preset_stats['preset_team_count']} teams. "
        f"Per-team shapes: max={shape_counts[0] if shape_counts else 0}, median={median_shapes}. "
        f"Top teams by shape count: {per_team[:10]}"
    )
    context.add_output_metadata(
        {
            "dry_run": True,
            **preset_stats,
            "team_count": len(per_team),
            "total_query_shapes_to_warm": len(queries),
            "total_underlying_requests": total_underlying_requests,
            "max_shapes_per_team": shape_counts[0] if shape_counts else 0,
            "median_shapes_per_team": median_shapes,
            "top_10_teams_by_shape_count": str(per_team[:10]),
        }
    )


@dagster.job(
    description="Warms web analytics query cache and precompute buckets for frequently-run queries fleet-wide",
    tags={
        "owner": JobOwners.TEAM_ANALYTICS.value,
        "dagster/web_analytics_cache_warming": "web_analytics_cache_warming",
        # Run-level backstop, enforced by Dagster run monitoring. The in-op
        # guards (stall windows, pass deadline) only bound executing shard
        # code; a run can also zombie at the orchestration layer — steps dying
        # to infra and idling between retries — while mutual exclusion skips
        # every scheduled tick. Sized above the worst legitimate case (3h shard
        # deadline + retry + step scheduling), far below the days a zombie
        # otherwise holds the slot.
        "dagster/max_runtime": 6 * 3600,
        # The agent default is 2 CPUs / 8Gi (charts: argocd/dagster/values). The
        # sharded pass runs one subprocess per shard, each compiling HogQL on its
        # own core, so the run pod needs CPU for the shards and memory for that
        # many Django interpreters. Capped at 6 CPUs: the dagster nodepool runs
        # 8-core nodes with ~7.9 allocatable, so an 8-CPU request never schedules.
        # Memory is temporarily 16Gi (was 12Gi) because runs were still OOM-killed
        # at 12Gi; lower it again once peak run memory is back under 12Gi.
        "dagster-k8s/config": {
            "container_config": {
                "resources": {
                    "requests": {"cpu": "6000m", "memory": "16Gi"},
                    "limits": {"memory": "16Gi"},
                }
            }
        },
    },
)
def web_analytics_cache_warming_job():
    floor_published = publish_volume_floor_op()
    queries = get_warmable_queries_op(floor_published)
    # Aliased so the config path stays ops.warm_queries_op.config — the shard op
    # takes the same WarmQueriesConfig, so saved Launchpad configs written for
    # the pre-sharding single op keep binding unchanged.
    warm_query_shards_op.alias("warm_queries_op")(queries)


@dagster.job(
    description="Dry run: report how many web analytics query shapes cache warming would warm, without warming",
    tags={
        "owner": JobOwners.TEAM_ANALYTICS.value,
        "dagster/web_analytics_cache_warming": "web_analytics_cache_warming_dry_run",
    },
)
def web_analytics_cache_warming_dry_run_job():
    queries = get_warmable_queries_op()
    report_warming_plan_op(queries)


@dagster.schedule(
    cron_schedule="3 * * * *",
    job=web_analytics_cache_warming_job,
    execution_timezone="UTC",
    tags={"owner": JobOwners.TEAM_ANALYTICS.value},
)
def web_analytics_cache_warming_schedule(context: dagster.ScheduleEvaluationContext):
    skip_reason = check_for_concurrent_runs(context)
    if skip_reason:
        return skip_reason

    return dagster.RunRequest(
        run_config={"ops": {"warm_queries_op": {"config": {"release_window_seconds": WARMING_RELEASE_WINDOW_SECONDS}}}}
    )
