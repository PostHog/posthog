"""What the observation window queries share: the watched edit, how an event reads its flag, and the query that counts
people per bucket and since the edit.

- Only people whose events carry `$feature/<key>` count, because the value of the others is unknown. An edit that
  enables the flag also counts the people whose events carry `$active_feature_flags`: a disabled flag is not in the
  `/flags` response, so no event carried `$feature/<key>` before the edit. The new events schema drops
  `$active_feature_flags` and checks for any `$feature/*` key instead, false values included, so there an app that
  loaded no flags at all does not count. The legacy events table counts it when the app sent an empty
  `$active_feature_flags`.
- A group flag counts groups, because it assigns whole groups at once. One large customer would otherwise meet the
  minimum volume by itself.
- `$feature/<key>` holds the variant key on a multivariate flag, so the exposed people there are the people with any
  value other than false.
- Each bucket also holds the counts since the edit. Per-bucket counts can't be added up, because a person can be in many
  buckets. The query keeps a `uniqState` per bucket and merges the states of the buckets so far, in the same scan.
- `uniq` is exact up to about 65,536 people per count and estimates above that. Each count is a separate estimate, so
  on a large flag a count of a subset can come out a little above the count of the whole, for example `exposed` above
  `with_flag`. `uniqExact` would keep every person id of every count of every bucket in memory, in a query that reads
  every event of the team.
- A person who had an exposed value counts only as exposed, also for the time before it. Most of the people that an edit
  moves have the old value for seconds, with no time to hit an error. As unexposed people they would lower that error
  rate, and a healthy rollout would look like a regression. So the unexposed people never had an exposed value, or in
  the counts by the properties of each event, never at an event in the watched conditions.
- The unexposed counts are differences of two counts, because a state of one bucket can't leave out the people who are
  exposed in another. The noise of two estimates can be larger than their difference. So the query also counts samples
  of the people, and the difference comes from the largest sample that `uniq` counts exactly.
- An edit moves the people of some conditions only, and the people that match no condition get false before and after
  it. The counts in the watched conditions leave the others out, in two ways that the backtest compares:
  - By `$feature_flag_reason`, which the SDKs put on `$feature_flag_called` from the `/flags` response. The reason names
    the condition that matched, but not the condition whose rollout left the person out, so on a flag with many
    conditions the people outside the rollout of any condition count. A server SDK that evaluates the flag locally
    sends no condition, so its people don't count. The SDKs send `$feature_flag_called` once per value of the flag, so a
    person whose value the edit kept sends none after it and doesn't count either. One scan of `$feature_flag_called`
    per kind of actor finds the reasons of every edit, and joins them to the events by the actor. A call counts for
    the events of its own bucket and of the buckets after it, so a bucket holds only what was known at its end.
  - By the properties of each event against the property filters of the conditions. Person properties come from the
    event, so an event without person processing does not match a person filter. A filter on another flag always
    matches, because the query can't evaluate a flag. A person who matches an earlier condition at 100% rollout gets
    the flag from it, so they don't count. A relative date such as "-7d" counts back from the range end, so a rerun
    of the same range gives the same counts. A condition that the query can't express, such as one on a deleted
    static cohort, leaves its edit without counts by properties. A value that ClickHouse rejects when the query runs,
    such as text compared with a number, leaves every edit without them.

`flag_windows/last_values.py` counts people by the last value they had, so the first rule doesn't hold there: it also
sees the people whose events don't carry the flag. It runs one query per kind of actor.

One query per team reads every watched edit: a query per edit would read the same events again.
"""

import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

import structlog
from rest_framework.exceptions import ValidationError

from posthog.schema import HogQLQueryModifiers, PersonsOnEventsMode

from posthog.hogql import ast
from posthog.hogql.constants import MAX_SELECT_RETURNED_ROWS, HogQLGlobalSettings
from posthog.hogql.parser import parse_expr
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import clone_expr

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.dataclasses import frozen
from posthog.errors import InternalCHQueryError
from posthog.models import Team

from products.feature_flags.backend.facade.flag_calls import FlagCalls
from products.feature_flags.backend.person_sampling import SPILL_GROUP_BY_AFTER_BYTES
from products.feature_flags.backend.user_blast_radius import (
    replace_proxy_properties,
    unevaluable_filters_as_validation_errors,
)

logger = structlog.get_logger(__name__)


@frozen
class QueryLimits:
    timeout_seconds: int
    max_threads: int


# The health check query settings (posthog/temporal/health_checks/query.py). Nobody waits for the result, so the scan of
# every event of a team leaves CPU to the queries people wait for.
TICK_LIMITS = QueryLimits(timeout_seconds=30, max_threads=2)
_limits: ContextVar[QueryLimits] = ContextVar("flag_window_query_limits", default=TICK_LIMITS)


@contextmanager
def query_limits(limits: QueryLimits) -> Iterator[None]:
    """Runs the window queries inside the block with `limits`. A backtest reads the whole span of a window in one
    query, which the limits of one tick can't cover."""
    token = _limits.set(limits)
    try:
        yield
    finally:
        _limits.reset(token)


# ClickHouse rejects these when a property filter compares a value it can't cast or compile: CANNOT_PARSE_TEXT,
# CANNOT_PARSE_DATETIME, TYPE_MISMATCH, CANNOT_PARSE_NUMBER and CANNOT_COMPILE_REGEXP.
PROPERTY_VALUE_ERROR_CODES = frozenset({6, 41, 53, 72, 427})

# The samples hold one in this many people. The last one is exact for up to about 15 million people.
SAMPLES = (1, 16, 256)
# A count that `uniq` gives exactly. It estimates above 65,536, and an estimate of more can come out a little below that.
EXACT_COUNT = 60_000

IN_BUCKET = "_finalizeAggregation({state})"
SINCE_EDIT = "uniqMerge({state}) OVER (ORDER BY bucket ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"


class ConditionMatch(StrEnum):
    REASON = "reason"
    PROPERTIES = "properties"


@frozen
class WatchedCondition:
    # The position of the condition in the flag after the edit. `$feature_flag_reason` counts from 1.
    position: int
    # The property filters of the condition, as `filters.groups` stores them.
    properties: tuple[Mapping[str, Any], ...]
    # The property filters of each earlier condition with a 100% rollout. A person who matches one of them gets the
    # flag from that condition, so the edit can't move them.
    earlier_at_full_rollout: tuple[tuple[Mapping[str, Any], ...], ...] = ()


@frozen
class WatchedEdit:
    """A flag edit that raised exposure, as the window queries read it."""

    # Names the edit in the result, for example the observation window or the activity log entry.
    id: str
    flag_key: str
    # Counts start here, because events before the edit carry the old value.
    edited_at: datetime
    # The group type that the flag aggregates by, or None for a person flag.
    group_type_index: int | None
    # The variants that the flag serves after the edit (`ExposureChange.served_variants`). Empty for a boolean flag.
    variants: tuple[str, ...]
    # The edit enabled the flag, so no event carried the flag before it.
    enables: bool
    # The conditions whose people the edit can move. Without them, the counts in the watched conditions are left out.
    conditions: tuple[WatchedCondition, ...] = ()


@frozen
class FlagRead:
    """How an event reads the flag of a watched edit, as HogQL expressions."""

    # The person, or the group for a group flag.
    actor: ast.Expr
    # A group flag needs the group on the event.
    has_actor: ast.Expr
    # The event carries `$feature/<key>`.
    carries_flag: ast.Expr
    # The event carries the flag, or loaded flags when the edit enables the flag.
    with_flag: ast.Expr
    # The event carries a value other than false.
    exposed: ast.Expr
    # The variant key on the event. Compare it with a served variant.
    variant_key: ast.Expr
    # The person (or group) is in a watched condition, by each way of matching. Empty without watched conditions.
    in_condition: Mapping[ConditionMatch, ast.Expr] = field(default_factory=dict)

    @property
    def unexposed(self) -> ast.Expr:
        """The event carries the value false, or loaded flags without this one when the edit enables the flag."""
        return parse_expr(
            "{with_flag} AND NOT {exposed}", placeholders={"with_flag": self.with_flag, "exposed": self.exposed}
        )

    def has_variant(self, variant: str) -> ast.Expr:
        return parse_expr(
            "{variant_key} = {variant}",
            placeholders={"variant_key": self.variant_key, "variant": ast.Constant(value=variant)},
        )


@frozen
class BucketRange:
    """The buckets of `[start, end)`. They start at `start`, not at a multiple of the bucket since the epoch, so a range
    that starts at an edit time does not begin with a partial bucket."""

    start: datetime
    end: datetime
    bucket: timedelta

    def __post_init__(self) -> None:
        seconds = self.bucket.total_seconds()
        if seconds < 1 or seconds != int(seconds):
            raise ValueError(f"A bucket must be a whole number of seconds, got {self.bucket}")
        if self.end <= self.start:
            raise ValueError(f"The range must end after it starts, got {self.start} to {self.end}")
        # HogQL caps the rows of a query, and a capped result would drop the newest buckets without an error.
        if self.buckets > MAX_SELECT_RETURNED_ROWS:
            raise ValueError(f"The range holds {self.buckets} buckets, more than {MAX_SELECT_RETURNED_ROWS}")

    @property
    def buckets(self) -> int:
        return math.ceil((self.end - self.start) / self.bucket)

    def end_of_bucket(self, timestamp: ast.Expr) -> ast.Expr:
        """The end of the bucket that holds `timestamp`."""
        return parse_expr(
            "{bucket} + toIntervalSecond({seconds})",
            placeholders={
                "bucket": self.bucket_of(timestamp),
                "seconds": ast.Constant(value=int(self.bucket.total_seconds())),
            },
        )

    def bucket_of(self, timestamp: ast.Expr) -> ast.Expr:
        """The start of the bucket that holds `timestamp`, which must not be before the range."""
        return parse_expr(
            "toStartOfInterval({timestamp}, toIntervalSecond({seconds}), {start})",
            placeholders={
                "timestamp": timestamp,
                "seconds": ast.Constant(value=int(self.bucket.total_seconds())),
                "start": ast.Constant(value=self.start),
            },
        )


@frozen
class BucketCounts:
    start: datetime
    # One value per condition, in the order the caller gave them.
    in_bucket: tuple[int, ...]
    # From the edit, or from the range start when it is later, to the end of this bucket. Each person counts once.
    since_edit: tuple[int, ...]


@frozen
class SplitCounts:
    """The people (or groups) of a flag, split by the value they had."""

    with_flag: int
    # With an exposed value.
    exposed: int
    # The rest of `with_flag`.
    unexposed: int
    # With an error under an exposed value.
    exposed_with_errors: int
    # The unexposed people with an error.
    unexposed_with_errors: int
    # The unexposed counts come from a sample of one in this many people, scaled up to everyone.
    unexposed_one_in: int


# One column for the exposed people with errors, and three per sample.
SPLIT_COLUMNS = 1 + 3 * len(SAMPLES)


def split_columns(
    actor: ast.Expr, *, with_flag: ast.Expr, exposed: ast.Expr, exposed_error: ast.Expr, unexposed_error: ast.Expr
) -> list[ast.Expr]:
    """The counts that `split_counts` reads, from expressions that hold for the rows of a person with the flag, with an
    exposed value, and with an error under each value."""
    # Without the exposed people, the last count is the people with errors who never had an exposed value.
    counts = [with_flag, exposed, ast.Or(exprs=[exposed, unexposed_error])]
    columns = [exposed_error, *counts]
    for one_in in SAMPLES[1:]:
        in_sample = parse_expr(
            "cityHash64({actor}) % {one_in} = 0", placeholders={"actor": actor, "one_in": ast.Constant(value=one_in)}
        )
        columns += [ast.And(exprs=[count, in_sample]) for count in counts]
    return columns


def split_counts(values: Sequence[int]) -> SplitCounts:
    exposed_with_errors, *by_sample = values
    samples = [(one_in, by_sample[3 * index : 3 * index + 3]) for index, one_in in enumerate(SAMPLES)]
    _, (with_flag, exposed, _) = samples[0]
    one_in, (sampled_with_flag, sampled_exposed, sampled_exposed_or_with_errors) = next(
        ((one_in, counts) for one_in, counts in samples if counts[0] <= EXACT_COUNT), samples[-1]
    )
    # Above the limit of the last sample, the counts are separate estimates, so a part can come out above the whole.
    unexposed = max(0, sampled_with_flag - sampled_exposed)
    unexposed_with_errors = min(unexposed, max(0, sampled_exposed_or_with_errors - sampled_exposed))
    return SplitCounts(
        with_flag=with_flag,
        exposed=exposed,
        unexposed=unexposed * one_in,
        exposed_with_errors=exposed_with_errors,
        unexposed_with_errors=unexposed_with_errors * one_in,
        unexposed_one_in=one_in,
    )


@frozen
class EditCounts:
    # The ways of matching that the edit has counts in the watched conditions for, in the order of their columns.
    matches: tuple[ConditionMatch, ...]
    buckets: tuple[BucketCounts, ...]


@frozen
class Actor:
    # The person, or the group that a group flag aggregates by.
    expr: ast.Expr
    # The event has the actor. A group flag needs the group on the event.
    present: ast.Expr


def actor_of(group_type_index: int | None) -> Actor:
    if group_type_index is None:
        return Actor(expr=ast.Field(chain=["person_id"]), present=ast.Constant(value=True))
    actor = ast.Field(chain=[f"$group_{group_type_index}"])
    return Actor(expr=actor, present=parse_expr("notEmpty({actor})", placeholders={"actor": actor}))


def read_flag(edit: WatchedEdit, in_condition: Mapping[ConditionMatch, ast.Expr]) -> FlagRead:
    actor = actor_of(edit.group_type_index)
    # A flag key can hold any character, so it goes in as an AST node, never as HogQL text.
    property_name = f"$feature/{edit.flag_key}"
    flag_value = ast.Call(name="toString", args=[ast.Field(chain=["properties", property_name])])
    carries_flag = parse_expr("isNotNull({flag_value})", placeholders={"flag_value": flag_value})
    if edit.enables:
        # JSONHas is the presence check that both events schemas translate. Server SDKs send `$feature/<key>` without
        # `$active_feature_flags`, so the people who carry the flag count too.
        with_flag = parse_expr(
            "JSONHas(properties, '$active_feature_flags') OR {carries_flag}",
            placeholders={"carries_flag": carries_flag},
        )
    else:
        with_flag = carries_flag
    # A split under 100% serves true to a person who matches the condition but draws no variant, so on a multivariate
    # flag every value but false counts as exposed.
    variant_key: ast.Expr = flag_value
    if {"true", "false"} & set(edit.variants):
        # The plain property read gives a variant named "true" or "false" the same value as a boolean flag. The JSON
        # functions keep the type on both events schemas, so a variant is a JSON string. On the legacy events table
        # they parse the whole `properties` column, so only these edits pay for them.
        variant_key = parse_expr(
            "if(JSONType(properties, {name}) = 'String', JSONExtractString(properties, {name}), '')",
            placeholders={"name": ast.Constant(value=property_name)},
        )
        exposed = parse_expr(
            "{variant_key} != '' OR {flag_value} = 'true'",
            placeholders={"variant_key": variant_key, "flag_value": flag_value},
        )
    elif edit.variants:
        # isNotNull, because HogQL reads a missing flag as not equal to 'false'.
        exposed = parse_expr(
            "{carries_flag} AND {flag_value} != 'false'",
            placeholders={"carries_flag": carries_flag, "flag_value": flag_value},
        )
    else:
        exposed = parse_expr("{flag_value} = 'true'", placeholders={"flag_value": flag_value})
    return FlagRead(
        actor=actor.expr,
        has_actor=actor.present,
        carries_flag=carries_flag,
        with_flag=with_flag,
        exposed=exposed,
        variant_key=variant_key,
        in_condition=in_condition,
    )


def _in_condition(
    team: Team,
    edit: WatchedEdit,
    by_reason: "_ReasonColumns | None",
    end: datetime,
    with_properties: bool,
    bucket_end: ast.Expr,
) -> dict[ConditionMatch, ast.Expr]:
    """`by_reason` holds the columns of `_reason_joins` for the edit, or None without watched conditions.
    `bucket_end` is the end of the bucket of the event."""
    if by_reason is None:
        return {}
    # A call after the bucket of the event doesn't count for it, so that each bucket holds only what a tick at its end
    # could know, also when one query reads many buckets.
    in_condition = {
        ConditionMatch.REASON: parse_expr(
            "{called} = 1 AND {first_call} < {bucket_end}",
            placeholders={"called": by_reason.called, "first_call": by_reason.first_call, "bucket_end": bucket_end},
        )
    }
    if not with_properties:
        return in_condition
    try:
        # The context turns every error of a filter that the query can't express into a ValidationError: a cohort that
        # was deleted after the edit or no longer exists, a cohort id that isn't a number, a filter type HogQL can't
        # convert. `property_to_expr` raises an AssertionError for a date filter whose value isn't a string.
        with unevaluable_filters_as_validation_errors():
            in_condition[ConditionMatch.PROPERTIES] = ast.Or(
                exprs=[_matches_condition(team, condition, end) for condition in edit.conditions]
            )
    except (ValidationError, AssertionError) as error:
        # The edit gets no counts by properties, so that the query still counts the other edits of the team. The
        # message can quote a filter value, such as an email pattern, so only its type goes to the logs.
        logger.warning(
            "flag_window_condition_without_expression",
            team_id=team.pk,
            flag_key=edit.flag_key,
            error_type=type(error).__name__,
        )
    return in_condition


def _matches_condition(team: Team, condition: WatchedCondition, end: datetime) -> ast.Expr:
    def matches(properties: Sequence[Mapping[str, Any]]) -> ast.Expr:
        return property_to_expr(
            replace_proxy_properties(team, {"properties": list(properties)}, now=end), team, scope="event"
        )

    # The query reads a filter on another flag as always true, so leaving out the people of an earlier condition with
    # one would leave out everyone.
    earlier = [
        properties
        for properties in condition.earlier_at_full_rollout
        if not any(prop.get("type") == "flag" for prop in properties)
    ]
    if not earlier:
        return matches(condition.properties)
    return ast.And(
        exprs=[
            matches(condition.properties),
            ast.Not(expr=ast.Or(exprs=[matches(properties) for properties in earlier])),
        ]
    )


def edits_by_actor(edits: Sequence[WatchedEdit]) -> dict[int | None, list[tuple[int, WatchedEdit]]]:
    """The edits with their position in `edits`, by the group type that their flag aggregates by."""
    by_actor: dict[int | None, list[tuple[int, WatchedEdit]]] = {}
    for index, edit in enumerate(edits):
        by_actor.setdefault(edit.group_type_index, []).append((index, edit))
    return by_actor


def _join_by_actor(table: ast.SelectQuery, alias: str, actor: Actor) -> ast.JoinExpr:
    return ast.JoinExpr(
        join_type="LEFT JOIN",
        table=table,
        alias=alias,
        constraint=ast.JoinConstraint(
            expr=parse_expr(
                "{joined_actor} = {actor}",
                placeholders={"joined_actor": ast.Field(chain=[alias, "actor"]), "actor": actor.expr},
            ),
            constraint_type="ON",
        ),
    )


@frozen
class _ReasonColumns:
    called: ast.Expr
    first_call: ast.Expr


def _reason_joins(
    team: Team, edits: Sequence[WatchedEdit], end: datetime
) -> tuple[list[ast.JoinExpr], dict[str, _ReasonColumns]]:
    """The joins that tell, for each edit with watched conditions, whether and when the actor of an event sent a flag
    call with a watched reason after the edit, and the columns of each edit. One join per kind of actor, so the query
    reads the flag calls once for all the edits of that kind."""
    watched_by_actor = {
        group_type_index: watched
        for group_type_index, all_edits in edits_by_actor(edits).items()
        if (watched := [(index, edit) for index, edit in all_edits if edit.conditions])
    }
    if not watched_by_actor:
        return [], {}
    calls = FlagCalls.of(team)
    joins: list[ast.JoinExpr] = []
    columns: dict[str, _ReasonColumns] = {}
    for group_type_index, watched in watched_by_actor.items():
        alias = "flag_reasons" if group_type_index is None else f"flag_reasons_{group_type_index}"
        actor = actor_of(group_type_index)
        reasons_by_edit = {edit.id: _watched_reasons(edit) for _, edit in watched}
        subquery = ast.SelectQuery(
            select=[
                ast.Alias(alias="actor", expr=calls.actor_column(group_type_index)),
                *[
                    column
                    for index, edit in watched
                    for column in _reason_aliases(
                        index, _called_with_watched_reason(edit, calls, reasons_by_edit[edit.id])
                    )
                ],
            ],
            select_from=ast.JoinExpr(table=ast.Field(chain=list(calls.table))),
            # The reasons of every watched edit keep only the calls that some column can count, and the HAVING keeps
            # only the actors that one does. That holds the join's table to the actors in a watched condition.
            where=parse_expr(
                """
                {only_calls}
                    AND timestamp >= {since}
                    AND timestamp < {end}
                    AND {flag_key} IN {flag_keys}
                    AND properties.$feature_flag_reason IN {reasons}
                    AND {has_actor}
                """,
                placeholders={
                    "only_calls": calls.only_calls,
                    "since": ast.Constant(value=min(edit.edited_at for _, edit in watched)),
                    "end": ast.Constant(value=end),
                    "flag_key": calls.flag_key,
                    "flag_keys": constants(edit.flag_key for _, edit in watched),
                    "reasons": constants(reason for reasons in reasons_by_edit.values() for reason in reasons),
                    "has_actor": actor.present,
                },
            ),
            group_by=[ast.Field(chain=["actor"])],
            having=ast.Or(
                exprs=[
                    parse_expr("{column} = 1", placeholders={"column": ast.Field(chain=[f"e{index}"])})
                    for index, _ in watched
                ]
            ),
        )
        joins.append(_join_by_actor(subquery, alias, actor))
        for index, edit in watched:
            columns[edit.id] = _ReasonColumns(
                called=ast.Field(chain=[alias, f"e{index}"]), first_call=ast.Field(chain=[alias, f"e{index}_first"])
            )
    return joins, columns


def _watched_reasons(edit: WatchedEdit) -> list[str]:
    # The descriptions of `FeatureFlagMatchReason` in rust/feature-flags/src/api/types.rs. "Out of rollout bound" names
    # no condition, so it can come from a watched condition or from any other.
    reasons = [f"Matched condition set {condition.position + 1}" for condition in edit.conditions]
    reasons.append("Out of rollout bound")
    return reasons


def _called_with_watched_reason(edit: WatchedEdit, calls: FlagCalls, reasons: Sequence[str]) -> _ReasonColumns:
    """Whether the actor sent a call with a watched reason after the edit, and the time of the first one."""
    watched_call = parse_expr(
        """
        {flag_key} = {edit_flag_key}
            AND timestamp >= {edited_at}
            AND properties.$feature_flag_reason IN {reasons}
        """,
        placeholders={
            "flag_key": calls.flag_key,
            "edit_flag_key": ast.Constant(value=edit.flag_key),
            "edited_at": ast.Constant(value=edit.edited_at),
            "reasons": constants(reasons),
        },
    )
    return _ReasonColumns(
        called=parse_expr("max({watched_call})", placeholders={"watched_call": watched_call}),
        first_call=parse_expr(
            "minIf(timestamp, {watched_call})", placeholders={"watched_call": clone_expr(watched_call)}
        ),
    )


def _reason_aliases(index: int, columns: _ReasonColumns) -> list[ast.Alias]:
    return [
        ast.Alias(alias=f"e{index}", expr=columns.called),
        ast.Alias(alias=f"e{index}_first", expr=columns.first_call),
    ]


def constants(values: Iterable[str]) -> ast.Tuple:
    return ast.Tuple(exprs=[ast.Constant(value=value) for value in sorted(set(values))])


def in_condition_columns(read: FlagRead, counts: Sequence[ast.Expr]) -> list[ast.Expr]:
    """Each of `counts`, only for the people in the watched conditions, for each way of matching that `read` has."""
    return [ast.And(exprs=[count, in_condition]) for in_condition in read.in_condition.values() for count in counts]


def read_in_condition(
    matches: Sequence[ConditionMatch], values: Sequence[int]
) -> dict[ConditionMatch, tuple[int, ...]]:
    """The values of the columns from `in_condition_columns`, split evenly between the ways of matching."""
    if not matches:
        return {}
    per_match = len(values) // len(matches)
    return {
        match: tuple(values[position * per_match : (position + 1) * per_match])
        for position, match in enumerate(matches)
    }


def _chain(joins: Sequence[ast.JoinExpr]) -> ast.JoinExpr | None:
    head: ast.JoinExpr | None = None
    for join in reversed(joins):
        head = replace(join, next_join=head)
    return head


def _states(index: int, edit: WatchedEdit, read: FlagRead, counts: Sequence[ast.Expr]) -> list[ast.Alias]:
    return [
        ast.Alias(
            alias=f"e{index}_{position}",
            expr=parse_expr(
                "uniqState(if({has_actor} AND timestamp >= {edited_at} AND {count}, {actor}, NULL))",
                placeholders={
                    "actor": read.actor,
                    "has_actor": read.has_actor,
                    "edited_at": ast.Constant(value=edit.edited_at),
                    "count": count,
                },
            ),
        )
        for position, count in enumerate(counts)
    ]


def run_window_query(team: Team, query: ast.SelectQuery, query_type: str) -> list[Any]:
    """The result rows of an observation window query, run with the settings that every window query shares."""
    limits = _limits.get()
    with tags_context(
        product=Product.FEATURE_FLAGS,
        feature=Feature.HEALTH_CHECK,
        team_id=team.pk,
        org_id=team.organization_id,
    ):
        response = execute_hogql_query(
            query,
            team=team,
            query_type=query_type,
            workload=Workload.OFFLINE,
            # The join that applies person merges costs seconds on large teams and moves the counts by a tiny
            # fraction, because a merge moves few people.
            modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_NO_OVERRIDE_PROPERTIES_ON_EVENTS
            ),
            # A query that breaks on timeout returns partial counts, which would read as lower counts.
            settings=HogQLGlobalSettings(
                max_execution_time=limits.timeout_seconds,
                max_threads=limits.max_threads,
                timeout_overflow_mode="throw",
                # The reason joins and the last values group by actor. On a large team the aggregation goes to disk
                # instead of failing the counts of every edit.
                max_bytes_before_external_group_by=SPILL_GROUP_BY_AFTER_BYTES,
            ),
        )
    return response.results or []


def run_bucket_query(
    team: Team,
    per_bucket: ast.SelectQuery,
    states_by_edit: Mapping[str, Sequence[ast.Alias]],
    buckets: int,
    query_type: str,
) -> dict[str, tuple[BucketCounts, ...]]:
    """The counts of each edit in each `bucket` of `per_bucket`, oldest first. `per_bucket` selects the bucket and one
    `uniqState` per count of each edit."""
    query = ast.SelectQuery(
        select=[
            ast.Field(chain=["bucket"]),
            *[
                parse_expr(template, placeholders={"state": ast.Field(chain=[state.alias])})
                for states in states_by_edit.values()
                for state in states
                for template in (IN_BUCKET, SINCE_EDIT)
            ],
        ],
        select_from=ast.JoinExpr(table=per_bucket),
        order_by=[ast.OrderExpr(expr=ast.Field(chain=["bucket"]), order="ASC")],
        # One row per bucket. HogQL adds LIMIT 100 to a query without one.
        limit=ast.Constant(value=buckets),
    )
    rows_by_edit: dict[str, list[BucketCounts]] = {edit_id: [] for edit_id in states_by_edit}
    for row in run_window_query(team, query, query_type):
        values = iter(row[1:])
        for edit_id, states in states_by_edit.items():
            # Each state gives the bucket's own value, then the value since the edit.
            pairs = [(int(next(values)), int(next(values))) for _ in states]
            rows_by_edit[edit_id].append(
                BucketCounts(
                    start=row[0],
                    in_bucket=tuple(pair[0] for pair in pairs),
                    since_edit=tuple(pair[1] for pair in pairs),
                )
            )
    return {edit_id: tuple(rows) for edit_id, rows in rows_by_edit.items()}


@frozen
class _BucketQuery:
    team: Team
    edits: Sequence[WatchedEdit]
    counts: Callable[[WatchedEdit, FlagRead], Sequence[ast.Expr]]
    bucket_range: BucketRange
    query_type: str
    event: str | None
    joins: tuple[ast.JoinExpr, ...]
    sample_one_in: int

    def run(self, with_properties: bool) -> dict[str, EditCounts]:
        # Each run builds its own tree, because resolving a query can change the nodes in it.
        start, end = self.bucket_range.start, self.bucket_range.end
        reason_joins, reason_columns = _reason_joins(self.team, self.edits, end)
        joins = [*(clone_expr(join) for join in self.joins), *reason_joins]
        reads = {
            edit.id: read_flag(
                edit,
                _in_condition(
                    self.team,
                    edit,
                    reason_columns.get(edit.id),
                    end,
                    with_properties,
                    self.bucket_range.end_of_bucket(ast.Field(chain=["timestamp"])),
                ),
            )
            for edit in self.edits
        }
        states_by_edit = {
            edit.id: _states(index, edit, reads[edit.id], self.counts(edit, reads[edit.id]))
            for index, edit in enumerate(self.edits)
        }
        where = parse_expr(
            "timestamp >= {start} AND timestamp < {end}",
            placeholders={"start": ast.Constant(value=start), "end": ast.Constant(value=end)},
        )
        if self.event is not None:
            where = ast.And(
                exprs=[where, parse_expr("event = {event}", placeholders={"event": ast.Constant(value=self.event)})]
            )
        per_bucket = ast.SelectQuery(
            select=[
                ast.Alias(alias="bucket", expr=self.bucket_range.bucket_of(ast.Field(chain=["timestamp"]))),
                *[state for states in states_by_edit.values() for state in states],
            ],
            select_from=ast.JoinExpr(
                table=ast.Field(chain=["events"]), sample=_sample(self.sample_one_in), next_join=_chain(joins)
            ),
            where=where,
            group_by=[ast.Field(chain=["bucket"])],
        )
        buckets = run_bucket_query(self.team, per_bucket, states_by_edit, self.bucket_range.buckets, self.query_type)
        return {
            edit_id: EditCounts(matches=tuple(read.in_condition), buckets=buckets[edit_id])
            for edit_id, read in reads.items()
        }


def _sample(one_in: int) -> ast.SampleExpr | None:
    if one_in == 1:
        return None
    return ast.SampleExpr(sample_value=ast.RatioExpr(left=ast.Constant(value=1), right=ast.Constant(value=one_in)))


def check_edit_ids(edits: Sequence[WatchedEdit]) -> None:
    if len({edit.id for edit in edits}) != len(edits):
        raise ValueError("Each watched edit needs its own id")


def counts_by_bucket(
    team: Team,
    edits: Sequence[WatchedEdit],
    counts: Callable[[WatchedEdit, FlagRead], Sequence[ast.Expr]],
    start: datetime,
    end: datetime,
    bucket: timedelta,
    query_type: str,
    event: str | None = None,
    joins: Sequence[ast.JoinExpr] = (),
    sample_one_in: int = 1,
) -> dict[str, EditCounts]:
    """For each edit, the people (or groups) that each of its `counts` holds for after the edit, in each bucket of
    `[start, end)` that has events, oldest bucket first. `query_type` names the query in the query log. `event` limits
    the scan to one event name. `joins` join tables to the events, so that the counts of every edit can read them.
    `sample_one_in` reads only the events of one in that many distinct ids, so the counts hold about that share of the
    people."""
    if sample_one_in < 1:
        raise ValueError(f"A sample holds one in at least 1 distinct id, got {sample_one_in}")
    bucket_range = BucketRange(start=start, end=end, bucket=bucket)
    check_edit_ids(edits)
    if not edits:
        return {}

    query = _BucketQuery(
        team=team,
        edits=edits,
        counts=counts,
        bucket_range=bucket_range,
        query_type=query_type,
        event=event,
        joins=tuple(joins),
        sample_one_in=sample_one_in,
    )
    try:
        return query.run(with_properties=True)
    except InternalCHQueryError as error:
        if error.code not in PROPERTY_VALUE_ERROR_CODES:
            raise
        # ClickHouse doesn't say which filter it rejected, so every edit loses its counts by properties. Its message
        # quotes the value it couldn't parse, so only the code goes to the logs.
        logger.warning("flag_window_properties_rejected", team_id=team.pk, code=error.code)
        return query.run(with_properties=False)
