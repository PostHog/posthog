import re
from typing import TYPE_CHECKING, Optional

from posthog.hogql.constants import LimitContext

from posthog.dataclasses import frozen
from posthog.hogql_queries.query_runner import get_query_runner_or_none
from posthog.models import Team

from products.web_analytics.backend.hogql_queries.web_goals_lazy_precompute import (
    can_use_lazy_precompute as can_use_goals_lazy_precompute,
)
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import (
    MAX_PRECOMPUTE_DAYS,
    SHAPE_CAP_KEY_IGNORED_QUERY_FIELDS,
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

if TYPE_CHECKING:
    from posthog.hogql_queries.query_runner import QueryRunner


# Query kinds that carry the `useWebAnalyticsPrecompute` per-query toggle.
LAZY_PRECOMPUTE_QUERY_KINDS = frozenset(
    {"WebStatsTableQuery", "WebOverviewQuery", "WebGoalsQuery", "WebVitalsPathBreakdownQuery"}
)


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


@frozen
class ReplayPlan:
    runner: Optional["QueryRunner"]
    query_json: dict
    lazy_eligible: bool


def build_replay_runner(team: Team, query_json: dict, observed_date_froms: list[str]) -> ReplayPlan:
    """Build the runner for a warming replay, deepening and widening the date
    range only for shapes the lazy path will actually serve. Returns the runner,
    replay json, and lazy eligibility — the caller holds raw-path replays to a higher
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
        return ReplayPlan(runner=None, query_json=eligible_json, lazy_eligible=False)
    if not _is_lazy_eligible(runner, eligible_json):
        if eligible_json is query_json:
            return ReplayPlan(runner=runner, query_json=query_json, lazy_eligible=False)
        # Raw path: replay the faithful original range, never the deepened/widened one.
        return ReplayPlan(
            runner=get_query_runner_or_none(query=query_json, team=team, limit_context=LimitContext.QUERY_ASYNC),
            query_json=query_json,
            lazy_eligible=False,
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
        return ReplayPlan(runner=lazy_runner, query_json=lazy_json, lazy_eligible=True)
    return ReplayPlan(runner=runner, query_json=eligible_json, lazy_eligible=True)
