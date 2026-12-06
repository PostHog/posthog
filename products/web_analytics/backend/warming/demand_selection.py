import gzip
import json
import time
import zlib
import logging
import statistics
from collections import defaultdict
from datetime import datetime
from typing import Optional

from django.conf import settings

import structlog
from prometheus_client import Gauge

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_log_archive import QUERY_LOG_ARCHIVE_DATA_TABLE
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.dataclasses import frozen
from posthog.models.instance_setting import get_instance_setting
from posthog.settings import CLICKHOUSE_CLUSTER
from posthog.storage import object_storage

from products.analytics_platform.backend.lazy_computation.stale_policy import SHARED_BACKGROUND_WARMING_TRIGGERS
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
    BACKGROUND_WARMING_TRIGGERS,
    SHAPE_CAP_KEY_IGNORED_QUERY_FIELDS,
    get_sticky_warm_shapes,
    is_team_above_volume_floor,
)
from products.web_analytics.backend.warming.predictive import arm_for, predictive_rollout_percent

logger = structlog.get_logger(__name__)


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
# inflate dry-run counts; warm_queries's `unsupported` outcome remains the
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
SELECTION_MAX_BYTES_TO_READ = 150 * 1024**4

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
    log: logging.Logger,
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

    log.info(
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
    log: logging.Logger,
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
    log.info(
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
    # SELECTION_MAX_BYTES_TO_READ — a finite value, not 0, so the ClickHouse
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

    with tags_context(
        product=Product.WEB_ANALYTICS,
        feature=Feature.CACHE_WARMUP,
        trigger="webAnalyticsQueryWarming",
        query_type="web_cache_warming_selection",
        ch_user=ClickHouseUser.WEB_ANALYTICS,
    ):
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
            settings={"max_bytes_to_read": SELECTION_MAX_BYTES_TO_READ, "max_execution_time": 600},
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
        rows = _apply_preset_lane(log, rows, minimum_query_count, rollout_percent)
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


@frozen
class SelectionSummary:
    query_count: int
    team_count: int
    predictive_rollout_percent: int
    predictive_query_count: int
    predictive_team_count: int
    sticky_count: int
    sticky_added: int
    floor_dropped: int
    cap_reached: bool
    from_cache: bool
    preset_lane_enabled: bool
    preset_shape_count: int
    preset_team_count: int
    presets_selected: int


@frozen
class WarmableSelection:
    queries: list[dict]
    summary: SelectionSummary


def select_warmable_queries(log: logging.Logger) -> WarmableSelection:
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
            log,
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
        log.info(f"Unioned {sticky_added} sticky check-miss shapes into the warm pass")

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
    log.info(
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
    log.info(
        f"Predictive warming rollout at {rollout_percent}%: {len(predictive_queries)} shapes across "
        f"{predictive_team_count} teams are in the predictive arm"
    )
    return WarmableSelection(
        queries=queries,
        summary=SelectionSummary(
            query_count=len(queries),
            team_count=team_count,
            predictive_rollout_percent=rollout_percent,
            predictive_query_count=len(predictive_queries),
            predictive_team_count=predictive_team_count,
            sticky_count=len(sticky),
            sticky_added=sticky_added,
            floor_dropped=floor_dropped,
            cap_reached=selection_cap_reached,
            from_cache=from_cache,
            preset_lane_enabled=preset_lane,
            preset_shape_count=preset_stats["preset_shape_count"],
            preset_team_count=preset_stats["preset_team_count"],
            presets_selected=preset_stats["presets_selected"],
        ),
    )


@frozen
class WarmingPlan:
    team_count: int
    total_query_shapes_to_warm: int
    total_underlying_requests: int
    max_shapes_per_team: int
    median_shapes_per_team: float
    top_10_teams_by_shape_count: list[tuple[int, int]]
    preset_shape_count: int
    preset_team_count: int
    presets_selected: int


def plan_warming(log: logging.Logger, queries: list[dict]) -> WarmingPlan:
    """Dry-run reporter: summarize what the warmer WOULD warm — team count, total
    query shapes, and the per-team distribution — without running (or
    precomputing) anything.

    Reuses the real selection, so the counts reflect exactly what a live run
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

    log.info(
        f"DRY RUN — would warm {len(queries)} query shapes across {len(per_team)} teams "
        f"(~{total_underlying_requests} underlying requests over the warming window). "
        f"Of those, {preset_stats['preset_shape_count']} shapes come from "
        f"{preset_stats['presets_selected']} saved presets across {preset_stats['preset_team_count']} teams. "
        f"Per-team shapes: max={shape_counts[0] if shape_counts else 0}, median={median_shapes}. "
        f"Top teams by shape count: {per_team[:10]}"
    )
    return WarmingPlan(
        team_count=len(per_team),
        total_query_shapes_to_warm=len(queries),
        total_underlying_requests=total_underlying_requests,
        max_shapes_per_team=shape_counts[0] if shape_counts else 0,
        median_shapes_per_team=median_shapes,
        top_10_teams_by_shape_count=per_team[:10],
        preset_shape_count=preset_stats["preset_shape_count"],
        preset_team_count=preset_stats["preset_team_count"],
        presets_selected=preset_stats["presets_selected"],
    )
