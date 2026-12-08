from __future__ import annotations

import copy
import math
import time
import uuid
import functools
import dataclasses
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Optional, TypeVar, cast

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, InterfaceError, OperationalError, connections
from django.db.models import QuerySet
from django.utils import timezone

import structlog
from clickhouse_driver.errors import SocketTimeoutError
from dateutil import parser
from pydantic import ValidationError as PydanticValidationError
from rest_framework.exceptions import ValidationError

from posthog.schema import HogQLQueryModifiers

from posthog.hogql import ast
from posthog.hogql.constants import (
    MAX_SELECT_RETURNED_ROWS,
    HogQLGlobalSettings,
    LimitContext,
    cap_flag_call_memory_settings,
    get_default_hogql_global_settings,
)
from posthog.hogql.database.database import Database
from posthog.hogql.hogql import HogQLContext
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.resolver_utils import extract_select_queries
from posthog.hogql.visitor import clone_expr

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import ClickHouseUser, Workload
from posthog.clickhouse.query_tagging import Feature, tag_queries, tags_context
from posthog.constants import PropertyOperatorType
from posthog.exceptions import (
    ClickHouseAtCapacity,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQuerySizeExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.models.event.new_events_schema import events_read_settings, events_route_scope
from posthog.models.person.sql import (
    DELETE_PERSON_FROM_STATIC_COHORT,
    DELETE_STALE_STATIC_COHORT_ROWS,
    DELETE_STATIC_COHORT_ROWS_BETWEEN_MARKERS,
    INSERT_COHORT_ALL_PEOPLE_FOR_REPLACE,
    INSERT_COHORT_ALL_PEOPLE_THROUGH_PERSON_ID,
    INSERT_PERSON_STATIC_COHORT,
    PERSON_STATIC_COHORT_TABLE,
    REPLACE_KEEPS_ROW,
    REPLACE_ROW_OFFSET,
    replace_keeps_row_params,
    static_cohort_membership_filter,
)
from posthog.models.property import Property, PropertyGroup
from posthog.models.property.parse import expand_cohort_properties, parse_property_group_data
from posthog.schema_enums import ChartDisplayType, ProductKey
from posthog.schema_migrations.upgrade import upgrade

from products.cohorts.backend.models.calculation_history import CohortCalculationHistory
from products.cohorts.backend.models.cohort import (
    PENDING_POPULATION_CLEARED,
    Cohort,
    CohortOrEmpty,
    CohortPopulationMode,
    _normalize_uuid,
)
from products.cohorts.backend.models.dependencies import get_cohort_dependents
from products.cohorts.backend.models.leaf_shape import walk_filter_leaves
from products.cohorts.backend.models.sql import RECALCULATE_COHORT_BY_ID

if TYPE_CHECKING:
    from celery import Task
    from celery.result import AsyncResult

    from posthog.personhog_client import ReadConsistency

# temporary marker to denote when cohortpeople table started being populated
TEMP_PRECALCULATED_MARKER = parser.parse("2021-06-07T15:00:00+00:00")

# Cohort query timeout settings
COHORT_QUERY_TIMEOUT_SECONDS = 1200  # Max execution time for ClickHouse cohort calculation queries
STATIC_COHORT_READ_BACK_WAITS_SECONDS = (0.25, 0.5, 1, 2, 4, 8)
# TOO_FEW_LIVE_REPLICAS: fewer replicas are alive than the quorum insert requires.
CLICKHOUSE_TOO_FEW_LIVE_REPLICAS_CODE = 285
# REPLICA_IS_NOT_IN_QUORUM: a sequentially consistent read reached a replica without the latest quorum part.
CLICKHOUSE_REPLICA_NOT_IN_QUORUM_CODE = 289
# UNKNOWN_STATUS_OF_INSERT: the client timed out waiting for quorum insert confirmation, so the write may still commit.
CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE = 319

_T = TypeVar("_T")


def _retry_on_clickhouse_code(fn: Callable[[], _T], *, code: int, waits: Sequence[float]) -> _T:
    """Retry ``fn`` after each wait in ``waits`` while it raises a ClickHouse error matching ``code``."""
    for wait_seconds in waits:
        try:
            return fn()
        except Exception as err:
            if getattr(err, "code", None) != code:
                raise
            time.sleep(wait_seconds)
    return fn()


def _retry_quorum_read(read_fn: Callable[[], _T]) -> _T:
    """Retry a sequentially consistent read on replica-not-in-quorum (289) before surfacing to the task."""
    return _retry_on_clickhouse_code(
        read_fn,
        code=CLICKHOUSE_REPLICA_NOT_IN_QUORUM_CODE,
        waits=STATIC_COHORT_READ_BACK_WAITS_SECONDS,
    )


COHORT_QUERY_TIMEOUT_SETTINGS = {
    "max_execution_time": COHORT_QUERY_TIMEOUT_SECONDS,
    "send_timeout": COHORT_QUERY_TIMEOUT_SECONDS,
    "receive_timeout": COHORT_QUERY_TIMEOUT_SECONDS,
}

# The cohorts ClickHouse user caps a query at 42 GiB. On ClickHouse 26.6 the ratio-based spill settings never
# trigger under a per-query cap, so the ratios are zero and the byte thresholds (half the cap) govern.
COHORT_QUERY_SPILL_SETTINGS = {
    "max_bytes_before_external_group_by": 21 * 1024**3,
    "max_bytes_before_external_sort": 21 * 1024**3,
    "max_bytes_ratio_before_external_group_by": 0,
    "max_bytes_ratio_before_external_sort": 0,
}


class CohortErrorCode(StrEnum):
    CAPACITY = "capacity"
    INTERRUPTED = "interrupted"
    TIMEOUT = "timeout"
    MEMORY_LIMIT = "memory_limit"
    DATA_LIMIT = "data_limit"
    QUERY_SIZE = "query_size"
    VALIDATION_ERROR = "validation_error"
    INVALID_REGEX = "invalid_regex"
    INCOMPATIBLE_TYPES = "incompatible_types"
    NO_PROPERTIES = "no_properties"
    FLAG_CHANGED = "flag_changed"
    FLAG_EVALUATION_FAILED = "flag_evaluation_failed"
    EMPTY_REPLACE = "empty_replace"
    POPULATION_CLAIM_INCOMPLETE = "population_claim_incomplete"
    REPLACE_DISABLED = "replace_disabled"
    UNKNOWN = "unknown"


UNEXPECTED_ERROR_MESSAGE = (
    "An error occurred while calculating this cohort. Please review your matching criteria or contact support."
)

ERROR_CODE_MESSAGES: dict[str, str] = {
    CohortErrorCode.CAPACITY: "The system was busy when this cohort was scheduled to calculate. It will automatically retry.",
    CohortErrorCode.INTERRUPTED: "Calculation was interrupted. It will automatically retry.",
    CohortErrorCode.TIMEOUT: "Cohort calculation was terminated for taking too long.",
    CohortErrorCode.MEMORY_LIMIT: "Cohort calculation was terminated for using too much memory.",
    CohortErrorCode.DATA_LIMIT: "Cohort calculation was terminated for reading too much data. Narrow the matching criteria, for example to a shorter date range.",
    CohortErrorCode.QUERY_SIZE: "The matching criteria produced a query that was too large.",
    CohortErrorCode.INVALID_REGEX: "This cohort contains an invalid regular expression. Please check your regex syntax in the matching criteria.",
    CohortErrorCode.NO_PROPERTIES: "This cohort has no matching criteria defined. Please add at least one.",
    CohortErrorCode.VALIDATION_ERROR: UNEXPECTED_ERROR_MESSAGE,
    CohortErrorCode.INCOMPATIBLE_TYPES: UNEXPECTED_ERROR_MESSAGE,
    CohortErrorCode.FLAG_CHANGED: "The feature flag changed while this cohort was being calculated. Please run the calculation again.",
    CohortErrorCode.FLAG_EVALUATION_FAILED: "We couldn't evaluate the feature flag for some people, so this cohort may be missing people who match it. Create a new cohort from the flag to try again.",
    CohortErrorCode.EMPTY_REPLACE: "The replace was stopped because the query matched no persons, so the cohort kept its existing members. Check the query for a typo, such as a misspelled property name.",
    CohortErrorCode.POPULATION_CLAIM_INCOMPLETE: "The replace could not start because its request timestamp is missing. Run the replace again.",
    CohortErrorCode.REPLACE_DISABLED: "The replace was stopped because this option is turned off. The cohort kept its existing members. Try again when the option is available.",
    CohortErrorCode.UNKNOWN: UNEXPECTED_ERROR_MESSAGE,
}


# Each of these codes ends in an instruction a static cohort cannot follow. CAPACITY and
# INTERRUPTED promise a retry that only the dynamic recalculation scheduler makes good on: the
# periodic queue excludes static cohorts, and the stuck-cohort sweeper only matches one still
# marked is_calculating. FLAG_CHANGED asks for the calculation to be run again, but a static
# cohort is populated once from the source it was created with. A cohort that nothing will re-run
# needs the same reason without the instruction.
NO_RETRY_ERROR_CODE_MESSAGES: dict[str, str] = {
    CohortErrorCode.CAPACITY: "The system was busy when this cohort was scheduled to calculate.",
    CohortErrorCode.INTERRUPTED: "Calculation was interrupted before it finished.",
    CohortErrorCode.FLAG_CHANGED: "The feature flag changed while this cohort was being populated. Create a new cohort from the flag to snapshot it again.",
}


def get_friendly_error_message(error_code: str | None, *, will_retry: bool = True) -> str | None:
    if error_code is None:
        return None
    if not will_retry and error_code in NO_RETRY_ERROR_CODE_MESSAGES:
        return NO_RETRY_ERROR_CODE_MESSAGES[error_code]
    return ERROR_CODE_MESSAGES.get(error_code, ERROR_CODE_MESSAGES[CohortErrorCode.UNKNOWN])


# ClickHouse ServerException.code_name -> CohortErrorCode
# Keys are lowercase; code_name is normalized via .lower() before lookup
_CLICKHOUSE_ERROR_MAPPING: dict[str, CohortErrorCode] = {
    "cannot_compile_regexp": CohortErrorCode.INVALID_REGEX,
    "memory_limit_exceeded": CohortErrorCode.MEMORY_LIMIT,
    "too_many_bytes": CohortErrorCode.DATA_LIMIT,
    "timeout_exceeded": CohortErrorCode.TIMEOUT,
    "no_common_type": CohortErrorCode.INCOMPATIBLE_TYPES,
}


def parse_error_code(e: Exception) -> CohortErrorCode:
    """Translate exceptions into CohortErrorCode for CohortCalculationHistory.error_code field."""
    match e:
        case ClickHouseAtCapacity():
            return CohortErrorCode.CAPACITY
        case SocketTimeoutError():
            return CohortErrorCode.INTERRUPTED
        case ClickHouseQueryTimeOut() | ClickHouseEstimatedQueryExecutionTimeTooLong():
            return CohortErrorCode.TIMEOUT
        case ClickHouseQueryMemoryLimitExceeded():
            return CohortErrorCode.MEMORY_LIMIT
        case ClickHouseQuerySizeExceeded():
            return CohortErrorCode.QUERY_SIZE
        case PydanticValidationError() | ValidationError():
            return CohortErrorCode.VALIDATION_ERROR
        case PopulationEmptyResult():
            return CohortErrorCode.EMPTY_REPLACE
        case PopulationClaimIncomplete():
            return CohortErrorCode.POPULATION_CLAIM_INCOMPLETE
        case ReplaceDisabled():
            return CohortErrorCode.REPLACE_DISABLED

    code_name = (getattr(e, "code_name", None) or "").lower()
    if code_name in _CLICKHOUSE_ERROR_MAPPING:
        return _CLICKHOUSE_ERROR_MAPPING[code_name]

    return CohortErrorCode.UNKNOWN


COHORT_STATS_COLLECTION_DELAY_SECONDS = 60  # Short delay to allow query_log to flush before collecting stats

logger = structlog.get_logger(__name__)


class StaticCohortReadBackIncomplete(Exception):
    pass


def _normalize_legacy_operators(properties: dict) -> None:
    # Legacy groups store operators that filters validation rejects: person properties often omit
    # `operator`, which every evaluator reads as exact, and cohort references use in/not_in where
    # filters use `negation`.
    for leaf in walk_filter_leaves(properties):
        if leaf.get("type") in ("person", "person_metadata") and leaf.get("operator") is None:
            leaf["operator"] = "exact"
        elif leaf.get("type") == "cohort" and leaf.get("operator") in ("in", "not_in", None):
            # Legacy readers negate when either `negation` or `not_in` is set, so the two never cancel out.
            if leaf.pop("operator", None) == "not_in":
                leaf["negation"] = True


def legacy_groups_to_filters(groups: list[dict] | None) -> dict | None:
    """Convert legacy `groups` into `filters`, or return None if they're empty or any group can't be converted.

    Copies `groups` first, because `Cohort.properties` rewrites them in place.
    """
    if not groups:
        return None
    try:
        dummy_cohort = Cohort(filters=None, groups=copy.deepcopy(groups))
        prop_group = dummy_cohort.properties
        if prop_group and prop_group.values:
            properties = prop_group.to_dict()
            # parse_property_group_data swallows an invalid group into an empty one, so reject any
            # empty group rather than store filters that match nobody.
            if not all(properties.get("values") or []):
                return None
            _normalize_legacy_operators(properties)
            return {"properties": properties}
    except Exception:
        logger.warning("cohort_legacy_groups_conversion_failed", exc_info=True)
    return None


def close_open_population_attempts(
    cohort_id: int, *, finished_at: datetime, started_before: datetime | None = None
) -> int:
    """Records the cohort's open calculation history rows as interrupted and returns how many it closed."""
    attempts = CohortCalculationHistory.objects.filter(cohort_id=cohort_id, finished_at__isnull=True)
    if started_before is not None:
        attempts = attempts.filter(started_at__lte=started_before)
    return attempts.update(
        finished_at=finished_at,
        error=get_friendly_error_message(CohortErrorCode.INTERRUPTED, will_retry=False),
        error_code=CohortErrorCode.INTERRUPTED,
    )


def save_recovery_bookkeeping(save_fn: Callable[[], _T], *, cohort_id: int, team_id: int | None = None) -> _T | None:
    """Persist post-calculation bookkeeping, surviving a Postgres connection dropped mid-recalculation.

    A long recalculation can outlive its connection (the server closes it unexpectedly); the first
    write afterwards then raises a connection error. Left unguarded on the error/finally recovery
    path, that cascades into "the connection is closed" - burying the real root-cause error and
    leaving the cohort stuck with is_calculating=True. Reconnect and retry once so the bookkeeping
    still lands and the original error is what propagates; if the retry fails too, swallow it and
    return None (a recovery write must never mask the failure it is recording).
    """
    try:
        return save_fn()
    except (InterfaceError, OperationalError):
        connections[DEFAULT_DB_ALIAS].close()  # next query opens a fresh connection
        try:
            return save_fn()
        except Exception as retry_error:
            # A swallowed retry means the cohort is stuck with is_calculating=True and no bookkeeping
            # recorded. Surface it to error tracking, matching how other swallowed cohort-calculation
            # errors are captured, so it alerts rather than only living in structured logs.
            logger.warning("cohort_recalc_recovery_save_failed", cohort_id=cohort_id, team_id=team_id, exc_info=True)
            capture_exception(retry_error, additional_properties={"cohort_id": cohort_id, "team_id": team_id})
            return None


def _schedule_cohort_stats_collection(
    task: Task, args: list[Any], *, countdown: int, cohort_id: int
) -> AsyncResult | None:
    """Queue the optional stats task. A broker failure must not fail the cohort calculation."""
    try:
        return task.apply_async(args=args, countdown=countdown)
    except Exception as e:
        logger.warning("cohort_stats_collection_schedule_failed", cohort_id=cohort_id, exc_info=True)
        capture_exception(e, additional_properties={"cohort_id": cohort_id})
        return None


def run_cohort_query(
    fn, *args, cohort_id: int, history: CohortCalculationHistory | None = None, query: str | None = None, **kwargs
):
    """
    Run a cohort calculation function with delayed query performance tracking.

    Args:
        fn: Function to execute
        cohort_id: ID of the cohort being calculated
        history_id: Optional UUID string of CohortCalculationHistory to update with delayed stats
        query: Optional SQL query string to be logged with stats
        *args, **kwargs: Arguments passed to fn

    Returns:
        tuple: (result, end_time) where end_time is when the query finished
    """
    tracking_uuid = uuid.uuid4().hex[:8]
    cohort_tag = f"cohort_calc:{tracking_uuid}"

    # Store the start time before running the query
    start_time = timezone.now()

    # Tag the query for tracking
    tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT, kind="cohort_calculation", id=cohort_tag)

    delayed_task = None
    # Use tags_context to protect tags during import (circular import resolution can corrupt context)
    with tags_context():
        from posthog.tasks.calculate_cohort import COHORT_CALCULATION_STARTED_COUNTER, collect_cohort_query_stats

        # Track that a calculation is starting (before it runs, so we catch OOMs)
        COHORT_CALCULATION_STARTED_COUNTER.inc()

        # Schedule delayed task to collect stats after query_log_archive is synced
        # Only if we have a history record to update and not in test mode
        if history and query and not (settings.TEST or settings.IN_EVAL_TESTING):
            delayed_task = _schedule_cohort_stats_collection(
                collect_cohort_query_stats,
                [cohort_tag, cohort_id, start_time.isoformat(), history.id, query],
                countdown=COHORT_QUERY_TIMEOUT_SECONDS + COHORT_STATS_COLLECTION_DELAY_SECONDS,
                cohort_id=cohort_id,
            )

    try:
        result = fn(*args, **kwargs)
        end_time = timezone.now()  # Capture when query actually finished

        # If calculation succeeded and we scheduled a delayed task, cancel it and run immediately
        # This avoids waiting the full timeout when the query completed quickly
        if delayed_task and history and query and not settings.TEST:
            try:
                delayed_task.revoke()  # Cancel the delayed task
            except Exception as e:
                logger.warning("cohort_stats_collection_revoke_failed", cohort_id=cohort_id, exc_info=True)
                capture_exception(e, additional_properties={"cohort_id": cohort_id})

            # Run immediately since the query already completed
            _schedule_cohort_stats_collection(
                collect_cohort_query_stats,
                [cohort_tag, cohort_id, start_time.isoformat(), history.id, query],
                countdown=COHORT_STATS_COLLECTION_DELAY_SECONDS,
                cohort_id=cohort_id,
            )

        return result, end_time

    finally:
        # Reset query tags to avoid affecting other queries
        from posthog.clickhouse.query_tagging import reset_query_tags

        reset_query_tags()


def get_clickhouse_query_stats(tag_matcher: str, cohort_id: int, start_time: datetime, team_id: int) -> Optional[dict]:
    """
    Retrieve query statistics from ClickHouse query_log_archive using query tags.
    Similar to approach in ee/benchmarks/helpers.py but adapted for cohort calculations.
    """
    if not tag_matcher:
        return None

    try:
        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT)
        result = sync_execute(
            """
            SELECT
                query_id,
                query_duration_ms,
                read_rows,
                read_bytes,
                written_rows,
                memory_usage,
                exception
            FROM query_log_archive
            WHERE
                lc_cohort_id = %(cohort_id)s
                AND team_id = %(team_id)s
                AND query LIKE %(matcher)s
                AND event_date >= %(start_date)s
                AND event_time >= %(start_time)s
            ORDER BY event_time DESC
            """,
            {
                "cohort_id": cohort_id,
                "team_id": team_id,
                "matcher": f"%{tag_matcher}%",
                "start_date": start_time.date(),
                "start_time": start_time,
            },
            settings={"max_execution_time": 10},
            workload=Workload.OFFLINE,
            ch_user=ClickHouseUser.COHORTS,
        )

        if result and len(result) > 0:
            # Helper function to safely get column values
            def get_column(rows, col_index):
                return [row[col_index] for row in rows if len(row) > col_index and row[col_index] is not None]

            # Get the most recent query (first row after ORDER BY event_time DESC)
            first_row = result[0]

            return {
                "query_id": first_row[0] if len(first_row) > 0 else None,
                "query_count": len(result),
                "query_duration_ms": int(sum(get_column(result, 1))),
                "read_rows": sum(get_column(result, 2)),
                "read_bytes": sum(get_column(result, 3)),
                "written_rows": sum(get_column(result, 4)),
                "memory_mb": int(sum(get_column(result, 5)) / 1024 / 1024) if get_column(result, 5) else 0,
                "exception": first_row[6] if len(first_row) > 6 else None,
            }

    except Exception as e:
        logger.exception("Failed to retrieve ClickHouse query stats", tag_matcher=tag_matcher, error=str(e))

    return None


def validate_actors_query_for_cohort(query_dict: dict[str, Any]) -> None:
    """Reject actor queries that would only fail once the populate task compiles them.

    Pydantic validation is not enough here: `day` is optional on `InsightActorsQuery`, but a
    time-series trends source cannot be compiled without it, so the cohort would save fine and
    then raise for good in the background populate task.
    """
    if query_dict.get("kind") != "ActorsQuery":
        return

    source = query_dict.get("source")
    if not isinstance(source, dict) or source.get("kind") != "InsightActorsQuery":
        return

    insight = source.get("source")
    if not isinstance(insight, dict) or insight.get("kind") != "TrendsQuery":
        return

    from products.product_analytics.backend.facade.queries import (  # noqa: PLC0415 — keeps posthog.schema off the startup path
        TrendsDisplay,
    )

    trends_filter = insight.get("trendsFilter")
    raw_display = trends_filter.get("display") if isinstance(trends_filter, dict) else None
    try:
        display = ChartDisplayType(raw_display) if raw_display else None
    except ValueError:
        return  # Pydantic validation owns unknown display types
    day = source.get("day")
    if TrendsDisplay(display).is_total_value():
        if day is not None:
            raise ValidationError("Do not provide a day for a total value trends insight.")
        return

    invalid_day_message = (
        "Provide a valid day for this time series trends insight. "
        "To choose a day in PostHog, open the insight and click a data point."
    )
    if not isinstance(day, str):
        raise ValidationError(invalid_day_message)

    try:
        parser.parse(day)
    except (ValueError, OverflowError):
        raise ValidationError(invalid_day_message) from None


def _sanitize_query_for_cohort(query_dict: dict) -> dict:
    """Strip fields unnecessary for cohort population.

    Cohort population only needs person IDs, so we remove recordings data
    (which can use complex UDFs like aggregate_funnel_array that may not
    be available or are needlessly expensive).

    Insight-derived actor queries may include ad-hoc modal search terms that
    should not narrow the saved cohort; direct Persons list queries use
    search as the primary filter and must keep it.
    """
    query_dict = copy.deepcopy(query_dict)

    if query_dict.get("kind") == "ActorsQuery":
        select = query_dict.get("select", [])
        query_dict["select"] = [s for s in select if s != "matched_recordings"]
        if not query_dict["select"]:
            query_dict["select"] = ["actor"]

        source = query_dict.get("source")
        if isinstance(source, dict):
            # Modal search while inspecting insight actors is UI-only.
            query_dict.pop("search", None)
            if source.get("includeRecordings"):
                source["includeRecordings"] = False

    return query_dict


def _select_list_positions_are_known(select_list: list[ast.Expr]) -> bool:
    """Whether ordinal N reliably maps to `select_list[N - 1]`.

    `*`, `table.*` and `COLUMNS(...)` are each a single node here and only fan out into one node per
    real column later, in the resolver. ClickHouse numbers positional arguments against that expanded
    list, so mapping an ordinal onto the unexpanded list would point at the wrong expression and
    silently change who ends up in the cohort. Leave those queries alone so they keep failing loudly
    instead.
    """
    for expr in select_list:
        if isinstance(expr, ast.Alias):
            expr = expr.expr
        if isinstance(expr, ast.ColumnsExpr):
            return False
        if isinstance(expr, ast.Field) and expr.chain and str(expr.chain[-1]) == "*":
            return False
    return True


def _is_bounded(select_query: ast.SelectQuery) -> bool:
    return select_query.limit is not None or select_query.offset is not None or select_query.limit_by is not None


def _select_queries_under_bounded_set(query: ast.SelectQuery | ast.SelectSetQuery) -> set[int]:
    """Return `id()` of every SELECT that sits beneath a set query with a LIMIT or OFFSET."""
    found: set[int] = set()

    def visit(node: ast.SelectQuery | ast.SelectSetQuery, bounded: bool) -> None:
        if isinstance(node, ast.SelectQuery):
            if bounded:
                found.add(id(node))
            return
        bounded = bounded or node.limit is not None or node.offset is not None
        visit(node.initial_select_query, bounded)
        for subsequent in node.subsequent_select_queries:
            visit(subsequent.select_query, bounded)

    visit(query, False)
    return found


def _inline_positional_references(select_query: ast.SelectQuery) -> None:
    """Replace positional GROUP BY/ORDER BY/LIMIT BY ordinals with the SELECT expression they point at.

    In ClickHouse a bare integer in GROUP BY/ORDER BY/LIMIT BY (`GROUP BY 2`) is a 1-based reference
    into the SELECT list. The events and persons branches replace that SELECT list with a single
    actor column, leaving any ordinal other than 1 dangling. Resolving each ordinal against the
    original SELECT list up front keeps the grouping and ordering semantics intact if those
    branches collapse the list.

    Ordinals nested inside GROUP BY GROUPING SETS are not resolved, because those entries are tuples
    of expressions rather than bare ordinals. Such a query keeps failing the way it does today.
    """
    if not _select_list_positions_are_known(select_query.select):
        return

    select_list = select_query.select

    def resolve(expr: ast.Expr) -> ast.Expr:
        if (
            isinstance(expr, ast.Constant)
            and isinstance(expr.value, int)
            and not isinstance(expr.value, bool)
            and 1 <= expr.value <= len(select_list)
        ):
            target = select_list[expr.value - 1]
            return clone_expr(target.expr if isinstance(target, ast.Alias) else target)
        return expr

    if select_query.group_by:
        select_query.group_by = [resolve(expr) for expr in select_query.group_by]

    if select_query.order_by:
        for order_expr in select_query.order_by:
            order_expr.expr = resolve(order_expr.expr)

    # Only the LIMIT BY expressions are positional; `n` is the per-group row count, not an ordinal.
    if select_query.limit_by:
        select_query.limit_by.exprs = [resolve(expr) for expr in select_query.limit_by.exprs]


def _select_expr_name(expr: ast.Expr) -> Optional[str]:
    if isinstance(expr, ast.Alias):
        return expr.alias
    if isinstance(expr, ast.Field):
        return str(expr.chain[-1])
    return None


def _wrap_select_query_with_column(
    select_query: ast.SelectQuery,
    source_column: str,
    target_alias: str,
    *,
    keep_distinct: bool = False,
) -> None:
    """Wrap `select_query` in `SELECT <source_column> AS <target_alias> FROM (<select_query>)` in place.

    Collapsing `select_query.select` to a single column in place strips sibling SELECT aliases and
    grouping columns, which breaks queries whose GROUP BY, HAVING, WHERE, bounded ORDER BY, or
    LIMIT BY clauses reference those columns or aliases. Wrapping in an outer SELECT preserves the
    inner query's column list and semantics while projecting only the target column, and keeps CTEs
    on the outer node so root CTEs remain visible across UNION branches.
    """
    inner = copy.copy(select_query)
    if not (keep_distinct or _is_bounded(inner)):
        inner.distinct = None
    inner.ctes = None
    # `print_cohort_hogql_query` picks the last select expression named `source_column`. A dotted field such
    # as `person.id` has no output name the outer query can select, so only that expression gets a unique alias.
    source_name = source_column
    select = list(inner.select)
    selected_index = max(i for i, expr in enumerate(select) if _select_expr_name(expr) == source_column)
    selected = select[selected_index]
    if isinstance(selected, ast.Field) and len(selected.chain) > 1:
        source_name = f"__cohort_{source_column}"
        taken = {_select_expr_name(expr) for expr in select}
        while source_name in taken:
            source_name = f"_{source_name}"
        select[selected_index] = ast.Alias(alias=source_name, expr=selected)
    inner.select = select

    wrapper = ast.SelectQuery(
        select=[ast.Alias(alias=target_alias, expr=ast.Field(chain=[source_name]))],
        select_from=ast.JoinExpr(table=inner),
        ctes=select_query.ctes,
    )
    for field in dataclasses.fields(ast.SelectQuery):
        setattr(select_query, field.name, getattr(wrapper, field.name))


def _select_columns(select_query: ast.SelectQuery) -> dict[str, ast.Expr]:
    columns: dict[str, ast.Expr] = {}
    for expr in select_query.select:
        if isinstance(expr, ast.Alias):
            columns[expr.alias] = expr.expr
        elif isinstance(expr, ast.Field):
            columns[str(expr.chain[-1])] = expr
    return columns


def _is_aggregating_or_multi_column(select_query: ast.SelectQuery) -> bool:
    return bool(
        select_query.group_by
        or select_query.having
        or select_query.group_by_mode == "all"
        or len(select_query.select) > 1
    )


def _selects_distinct_id_only(select_query: ast.SelectQuery) -> bool:
    columns = _select_columns(select_query)
    return "distinct_id" in columns and not any(name in columns for name in ("person_id", "actor_id", "id"))


def print_cohort_hogql_query(cohort: Cohort, hogql_context: HogQLContext, *, team: Team) -> str:
    from posthog.hogql_queries.query_runner import get_query_runner

    if not cohort.query:
        raise ValueError("Cohort has no query")

    # The stored query (and any insight query nested in its source) may predate the current schema
    query_dict = upgrade(_sanitize_query_for_cohort(cast(dict, cohort.query)))

    query = get_query_runner(query_dict, team=team, limit_context=LimitContext.COHORT_CALCULATION).to_query()

    uses_distinct_id = False
    uses_actor_id = False

    queries_under_bounded_set = _select_queries_under_bounded_set(query)

    # Every branch of a UNION must resolve `distinct_id` the same way, so one grouped or multi-column
    # `distinct_id` branch sends all `distinct_id` branches through the person_distinct_id2 lookup.
    union_resolves_distinct_ids = any(
        _selects_distinct_id_only(select_query) and _is_aggregating_or_multi_column(select_query)
        for select_query in extract_select_queries(query)
    )

    for select_query in extract_select_queries(query):
        # Positional GROUP BY/ORDER BY ordinals (e.g. `GROUP BY 2`) reference the Nth SELECT
        # expression. The events and persons branches replace that SELECT list with a single actor
        # column, which leaves those ordinals pointing past the end of the new one-column list, so
        # ClickHouse rejects the query with an out-of-bounds positional argument error. Inline
        # the referenced expressions now so the references survive if those branches collapse the list.
        _inline_positional_references(select_query)

        # Ordering is meaningless for an unbounded cohort, and an ORDER BY that references a
        # computed select alias (e.g. `ai_active_days`) would dangle if the events or persons
        # branch replaces the SELECT with just the actor column, breaking HogQL resolution. Drop
        # it — but only when the query is unbounded. With a LIMIT/OFFSET the ordering decides
        # which rows survive, so dropping it would silently make membership a non-deterministic
        # subset; keep both so a bounded "top N" cohort stays deterministic.
        if not _is_bounded(select_query):
            select_query.order_by = None

        columns = _select_columns(select_query)
        actor_column = next((name for name in ("person_id", "actor_id", "id") if name in columns), None)
        distinct_id_column = columns.get("distinct_id")
        table = select_query.select_from.table if select_query.select_from else None
        is_aggregating_or_multi_column = _is_aggregating_or_multi_column(select_query)
        if actor_column is not None:
            if is_aggregating_or_multi_column:
                _wrap_select_query_with_column(
                    select_query, actor_column, "actor_id", keep_distinct=id(select_query) in queries_under_bounded_set
                )
            else:
                select_query.select = [ast.Alias(expr=columns[actor_column], alias="actor_id")]
            uses_actor_id = True
        elif distinct_id_column is not None and (is_aggregating_or_multi_column or union_resolves_distinct_ids):
            _wrap_select_query_with_column(
                select_query, "distinct_id", "distinct_id", keep_distinct=id(select_query) in queries_under_bounded_set
            )
            uses_distinct_id = True
        elif isinstance(table, ast.Field) and table.chain[-1] == "events":
            select_query.select = [ast.Alias(expr=ast.Field(chain=["person", "id"]), alias="actor_id")]
            uses_actor_id = True
        elif isinstance(table, ast.Field) and table.chain[-1] == "persons":
            select_query.select = [ast.Alias(expr=ast.Field(chain=["id"]), alias="actor_id")]
            uses_actor_id = True
        elif distinct_id_column is not None:
            select_query.select = [ast.Alias(expr=distinct_id_column, alias="distinct_id")]
            uses_distinct_id = True
        else:
            raise ValueError("Could not find a person_id, actor_id, id, or distinct_id column in the query")

    # Check for mixed ID types in UNION queries
    if uses_distinct_id and uses_actor_id:
        raise ValueError(
            "UNION queries with mixed ID types are not currently supported. "
            "All SELECT queries in the UNION must use the same ID type (either person_id/actor_id or distinct_id)."
        )

    hogql_context.enable_select_queries = True
    hogql_context.limit_top_select = False
    create_default_modifiers_for_team(team, hogql_context.modifiers)

    # The HogQL default of 0 would override the spill threshold the caller sets on the ClickHouse client.
    settings = HogQLGlobalSettings(
        max_execution_time=COHORT_QUERY_TIMEOUT_SECONDS, max_bytes_before_external_group_by=None
    )

    # If we're using distinct_id, wrap the query to resolve to person_id
    if uses_distinct_id:
        # Print the inner query without settings - we'll add them to the wrapper
        base_query = prepare_and_print_ast(query, context=hogql_context, dialect="clickhouse")[0]

        # Format settings as key=value pairs
        settings_pairs = {k: str(v) for k, v in settings.model_dump().items() if v is not None}
        settings_pairs.update(
            {key: str(value) for key, value in events_read_settings(hogql_context.uses_new_events_schema()).items()}
        )
        settings_clause = ""
        if settings_pairs:
            settings_str = ", ".join([f"{key}={value}" for key, value in settings_pairs.items()])
            settings_clause = f" SETTINGS {settings_str}"

        # Wrap with person_distinct_id2 lookup using raw SQL since it's not a HogQL table
        wrapped_query = f"""
        SELECT DISTINCT argMax(person_id, version) as actor_id
        FROM person_distinct_id2
        WHERE distinct_id IN (
            SELECT DISTINCT distinct_id FROM ({base_query})
        ) AND team_id = %(team_id)s
        GROUP BY distinct_id
        HAVING argMax(is_deleted, version) = 0
        """.strip()

        return f"{wrapped_query}{settings_clause}"

    return prepare_and_print_ast(query, context=hogql_context, dialect="clickhouse", settings=settings)[0]


def format_static_cohort_query(cohort: Cohort, index: int, prepend: str) -> tuple[str, dict[str, Any]]:
    cohort_id = cohort.pk
    return (
        f"SELECT person_id as id FROM {PERSON_STATIC_COHORT_TABLE} WHERE cohort_id = %({prepend}_cohort_id_{index})s AND team_id = %(team_id)s",
        {f"{prepend}_cohort_id_{index}": cohort_id},
    )


def get_count_operator(count_operator: Optional[str]) -> str:
    if count_operator == "gte":
        return ">="
    elif count_operator == "lte":
        return "<="
    elif count_operator == "gt":
        return ">"
    elif count_operator == "lt":
        return "<"
    elif count_operator == "eq" or count_operator == "exact" or count_operator is None:
        return "="
    else:
        raise ValidationError("count_operator must be gte, lte, eq, or None")


def get_count_operator_ast(count_operator: Optional[str]) -> ast.CompareOperationOp:
    if count_operator == "gte":
        return ast.CompareOperationOp.GtEq
    elif count_operator == "lte":
        return ast.CompareOperationOp.LtEq
    elif count_operator == "gt":
        return ast.CompareOperationOp.Gt
    elif count_operator == "lt":
        return ast.CompareOperationOp.Lt
    elif count_operator == "eq" or count_operator == "exact" or count_operator is None:
        return ast.CompareOperationOp.Eq
    else:
        raise ValidationError("count_operator must be gte, lte, eq, or None")


def is_precalculated_query(cohort: Cohort) -> bool:
    if (
        cohort.last_calculation
        and cohort.last_calculation > TEMP_PRECALCULATED_MARKER
        and settings.USE_PRECALCULATED_CH_COHORT_PEOPLE
        and not cohort.is_static  # static cohorts are handled within the regular cohort filter query path
    ):
        return True
    else:
        return False


def _trim_trailing_settings(sql: str) -> str:
    # ClickHouse rejects a top-level SETTINGS clause when the SELECT is embedded as a subquery, so trim it.
    return sql[: sql.rfind("SETTINGS")]


# Every INSERT creates a new part. Callers that add a few people per call, such as a workflow step that runs once
# per person, would create one part per person, so ClickHouse buffers small inserts into shared parts instead.
STATIC_COHORT_ASYNC_INSERT_MAX_ROWS = 100


# UNSATISFIED_QUORUM_FOR_PREVIOUS_WRITE. With insert_quorum_parallel=0, a quorum insert fails up front while another
# quorum insert to the table still waits for its quorum, before it writes anything, so retrying it can't duplicate rows.
CLICKHOUSE_QUORUM_LOCKED_CODE = 286
# Adds wait up to 7 s for an active replace's quorum insert to finish (and up to 2 s for the quorum itself)
# before failing retryably with 503, keeping the workflow endpoint inside Node's 15 s per-attempt timeout
# (computed: 2 s lock wait + 7 s retries + 2 s quorum + 2–3.5 s work).
QUORUM_LOCK_RETRY_WAITS_SECONDS = (0.5, 1.5, 2, 3)
QUORUM_LOCK_RETRY_AFTER_SECONDS = math.ceil(sum(QUORUM_LOCK_RETRY_WAITS_SECONDS))
# Short in-process retries for a replace insert colliding with a quick quorum add; prolonged contention falls through
# to the Celery task retry, which mints a fresh marker instead of burning the task's time limit re-running SELECT.
REPLACE_INSERT_QUORUM_LOCK_RETRY_WAITS_SECONDS = (1, 3)


def insert_static_cohort(
    person_uuids: Sequence[Optional[uuid.UUID]], cohort_id: int, *, team_id: int, quorum: bool = False
):
    """Write the people's rows to person_static_cohort, stamped with the current second.

    With ``quorum``, the rows are written as a synchronous quorum insert, never buffered, so a sequentially
    consistent read that follows either sees them or fails. A replace's prune reads that way, so an add made
    during a replace uses it. A quorum lock held by another insert is waited out and retried, raising
    ``StaticCohortQuorumLocked`` before any Postgres write if the retry budget is exhausted.
    """
    tag_queries(
        product=ProductKey.COHORTS,
        cohort_id=cohort_id,
        team_id=team_id,
        name="insert_static_cohort",
        feature=Feature.COHORT,
    )
    persons = [
        {
            "id": str(uuid.uuid4()),
            "person_id": str(person_uuid),
            "cohort_id": cohort_id,
            "team_id": team_id,
            "_timestamp": population_timestamp_now(),
        }
        for person_uuid in person_uuids
    ]
    if quorum:
        try:
            _retry_on_clickhouse_code(
                lambda: sync_execute(INSERT_PERSON_STATIC_COHORT, persons, settings=ADD_INSERT_QUORUM_SETTINGS),
                code=CLICKHOUSE_QUORUM_LOCKED_CODE,
                waits=QUORUM_LOCK_RETRY_WAITS_SECONDS,
            )
            return
        except Exception as err:
            if getattr(err, "code", None) in (
                CLICKHOUSE_QUORUM_LOCKED_CODE,
                CLICKHOUSE_UNKNOWN_STATUS_OF_INSERT_CODE,
            ):
                logger.warning(
                    "static_cohort_quorum_lock_exhausted",
                    cohort_id=cohort_id,
                    team_id=team_id,
                    person_count=len(persons),
                    error_code=getattr(err, "code", None),
                )
                raise StaticCohortQuorumLocked(
                    f"ClickHouse quorum lock held across retries while adding to static cohort {cohort_id}"
                ) from err
            raise
    # wait_for_async_insert returns only after the buffer is flushed, so a failed write still raises and a
    # following membership read sees the row.
    insert_settings = (
        {"async_insert": 1, "wait_for_async_insert": 1} if len(persons) <= STATIC_COHORT_ASYNC_INSERT_MAX_ROWS else None
    )
    sync_execute(INSERT_PERSON_STATIC_COHORT, persons, settings=insert_settings)


def remove_person_from_static_cohort(person_uuid: uuid.UUID, cohort_id: int, *, team_id: int):
    remove_people_from_static_cohort([person_uuid], cohort_id, team_id=team_id)


def remove_people_from_static_cohort(
    person_uuids: Sequence[uuid.UUID], cohort_id: int, *, team_id: int, wait_for_local_replica: bool = False
):
    """Remove people from a static cohort in ClickHouse, in one mutation. A delete per person can pass the table's
    limit on unfinished mutations.

    Uses DELETE FROM with mutations_sync=0 and lightweight_deletes_sync=0 to avoid replica
    synchronization issues when some replicas are inactive. In tests, uses synchronous mutations
    for deterministic behavior. This is an exception to PostHog's usual pattern due to the table
    lacking an is_deleted and version columns.
    """
    tag_queries(
        product=ProductKey.COHORTS,
        cohort_id=cohort_id,
        team_id=team_id,
        name="remove_person_from_static_cohort",
        feature=Feature.COHORT,
    )

    sync_execute(
        DELETE_PERSON_FROM_STATIC_COHORT,
        {
            "person_ids": [str(person_uuid) for person_uuid in person_uuids],
            "cohort_id": cohort_id,
            "team_id": team_id,
        },
        settings=_static_cohort_delete_settings(wait_for_local_replica=wait_for_local_replica),
    )


def get_static_cohort_size(
    *,
    cohort_id: int,
    team_id: int,
    consistency: ReadConsistency = "eventual",
) -> int:
    return count_cohort_members(team_id=team_id, cohort_id=cohort_id, consistency=consistency)


def recalculate_cohortpeople(cohort: Cohort, pending_version: int, *, initiating_user_id: Optional[int]) -> int:
    """
    Recalculate cohort people for all environments of the project.
    NOTE: Currently, this only returns the count for the team where the cohort was created. Instead, it should return for all teams.
    """
    relevant_teams = Team.objects.order_by("id").filter(project_id=cohort.team.project_id)
    count_by_team_id: dict[int, int] = {}
    tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT, cohort_id=cohort.id)
    if initiating_user_id:
        tag_queries(user_id=initiating_user_id)
    for team in relevant_teams:
        tag_queries(team_id=team.id)
        # The count of a dynamic cohort is the number of rows its insert wrote. A second query that counts the
        # rows can reach a replica that has not received them yet, and the cohort then publishes a count of 0.
        count = _recalculate_cohortpeople_for_team(cohort, pending_version, team)
        if cohort.is_static:
            count = get_static_cohort_size(cohort_id=cohort.id, team_id=team.id)
        count_by_team_id[team.id] = count

    return count_by_team_id[cohort.team_id]


def _recalculate_cohortpeople_for_team(cohort: Cohort, pending_version: int, team: Team) -> int:
    tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT, name="recalculate_cohortpeople_for_team_hogql")

    history = CohortCalculationHistory.objects.create(
        team=team, cohort=cohort, filters=cohort.properties.to_dict() if cohort.properties.values else {}
    )

    try:
        result = _recalculate_cohortpeople_for_team_hogql(cohort, pending_version, team, history)
        return result

    except Exception as e:
        history.finished_at = timezone.now()
        history.error = str(e)
        history.error_code = parse_error_code(e)
        # The recalculation may have died because Postgres dropped the connection; record the
        # failure resiliently so it reconnects instead of re-raising "connection is closed" and
        # masking the real error e.
        save_recovery_bookkeeping(
            lambda: history.save(update_fields=["finished_at", "error", "error_code"]),
            cohort_id=cohort.pk,
            team_id=team.id,
        )
        raise


def hogql_cohort_subquery_sql(
    cohort: Cohort,
    *,
    team: Team,
    bypass_warehouse_access_control: bool = False,
    bypass_property_access_control: bool = False,
) -> tuple[str, HogQLContext]:
    from posthog.hogql_queries.hogql_cohort_query import HogQLCohortQuery

    executor = HogQLCohortQuery(cohort=cohort, team=team).get_query_executor(
        bypass_warehouse_access_control=bypass_warehouse_access_control,
        bypass_property_access_control=bypass_property_access_control,
    )
    sql, hogql_context = executor.generate_clickhouse_sql()

    return _trim_trailing_settings(sql), hogql_context


def _recalculate_cohortpeople_for_team_hogql(
    cohort: Cohort, pending_version: int, team: Team, history: CohortCalculationHistory
) -> int:
    cohort_params: dict[str, Any]
    hogql_context: HogQLContext | None = None
    if cohort.is_static:
        cohort_query, cohort_params = format_static_cohort_query(cohort, 0, prepend="")
    elif not cohort.properties.values:
        history.finished_at = timezone.now()
        history.count = 0
        history.error = "Cohort has no properties defined"
        history.error_code = CohortErrorCode.NO_PROPERTIES
        history.save(update_fields=["finished_at", "count", "error", "error_code"])
        return 0
    else:
        # SECURITY-SENSITIVE: recalculation always executes without warehouse or property access control.
        # It is internal maintenance of a team-owned definition with no acting user - access is
        # enforced when the filters are saved (CohortSerializer), and failing here would only
        # silently freeze the cohort's membership.
        cohort_query, hogql_context = hogql_cohort_subquery_sql(
            cohort, team=team, bypass_warehouse_access_control=True, bypass_property_access_control=True
        )
        cohort_params = hogql_context.values

    # Group the member IDs so that the number of rows the insert writes is the number of distinct people.
    # A static cohort's count comes from personhog, so its insert is not grouped.
    recalculate_cohortpeople_sql = RECALCULATE_COHORT_BY_ID.format(
        cohort_filter=cohort_query, group_by="" if cohort.is_static else "GROUP BY id"
    )

    def execute_query():
        tag_queries(
            product=ProductKey.COHORTS,
            kind="cohort_calculation",
            query_type="CohortsQueryHogQL",
            feature=Feature.COHORT,
            cohort_id=cohort.pk,
            team_id=team.id,
        )
        settings = get_default_hogql_global_settings(team_id=team.id).model_dump(exclude_none=True)
        # This runs INSERT INTO cohortpeople; readonly=2 (a HogQLGlobalSettings default) would make
        # ClickHouse reject the write, so drop it — same as the preaggregation INSERT path.
        settings.pop("readonly", None)
        settings.update(
            {
                **COHORT_QUERY_TIMEOUT_SETTINGS,
                "optimize_on_insert": 0,
                **COHORT_QUERY_SPILL_SETTINGS,
            }
        )
        if hogql_context is not None:
            settings.update(events_read_settings(hogql_context.uses_new_events_schema()))
            if hogql_context.cap_flag_call_memory:
                cap_flag_call_memory_settings(settings)

        return sync_execute(
            recalculate_cohortpeople_sql,
            {
                **cohort_params,
                "cohort_id": cohort.pk,
                "team_id": team.id,
                "new_version": pending_version,
            },
            settings=settings,
            workload=Workload.OFFLINE,
            ch_user=ClickHouseUser.COHORTS,
            team_id=team.id,
        )

    result, query_end_time = run_cohort_query(
        execute_query,
        cohort_id=cohort.pk,
        history=history,
        query=recalculate_cohortpeople_sql,
    )

    # sync_execute returns the number of rows an insert wrote, or an empty list when it wrote none.
    count = 0 if result == [] else result
    history.finished_at = query_end_time
    history.count = count
    history.save(update_fields=["finished_at", "count"])
    return count


def simplified_cohort_filter_properties(cohort: Cohort, team: Team, is_negated=False) -> PropertyGroup:
    """
    'Simplifies' cohort property filters, removing team-specific context from properties.
    """
    if cohort.is_static:
        return PropertyGroup(
            type=PropertyOperatorType.AND,
            values=[Property(type="static-cohort", key="id", value=cohort.pk, negation=is_negated)],
        )

    # Cohort has been precalculated
    if is_precalculated_query(cohort):
        return PropertyGroup(
            type=PropertyOperatorType.AND,
            values=[
                Property(
                    type="precalculated-cohort",
                    key="id",
                    value=cohort.pk,
                    negation=is_negated,
                )
            ],
        )

    # Cohort can have multiple match groups.
    # Each group is either
    # 1. "user has done X in time range Y at least N times" or
    # 2. "user has properties XYZ", including belonging to another cohort
    #
    # Users who match _any_ of the groups are considered to match the cohort.

    for property in cohort.properties.flat:
        if property.type == "behavioral":
            # TODO: Support behavioral property type in other insights
            return PropertyGroup(
                type=PropertyOperatorType.AND,
                values=[Property(type="cohort", key="id", value=cohort.pk, negation=is_negated)],
            )

        elif property.type == "cohort":
            # If entire cohort is negated, just return the negated cohort.
            if is_negated:
                return PropertyGroup(
                    type=PropertyOperatorType.AND,
                    values=[
                        Property(
                            type="cohort",
                            key="id",
                            value=cohort.pk,
                            negation=is_negated,
                        )
                    ],
                )
            # :TRICKY: We need to ensure we don't have infinite loops in here
            # guaranteed during cohort creation
            return expand_cohort_properties(parse_property_group_data(cohort.properties.to_dict()), team)

    # We have person properties only
    # TODO: Handle negating a complete property group
    if is_negated:
        return PropertyGroup(
            type=PropertyOperatorType.AND,
            values=[Property(type="cohort", key="id", value=cohort.pk, negation=is_negated)],
        )
    else:
        return cohort.properties


def _get_cohort_ids_by_person_uuid(uuid: str, team: Team, database: Database) -> list[int]:
    # Deferred: posthog.hogql.query reaches posthog.models.property.util, which imports this module.
    from posthog.hogql.query import execute_hogql_query  # noqa: PLC0415

    tag_queries(product=ProductKey.COHORTS, name="get_cohort_ids_by_person_uuid", feature=Feature.COHORT)
    res = execute_hogql_query(
        """
        SELECT cohort_id, argMax(version, version) AS latest_version
        FROM raw_cohort_people
        WHERE person_id = {person_id}
        GROUP BY cohort_id
        HAVING argMax(sign, version) > 0
        LIMIT {limit}
        """,
        placeholders={
            "person_id": ast.Constant(value=uuid),
            "limit": ast.Constant(value=MAX_SELECT_RETURNED_ROWS),
        },
        team=team,
        query_type="get_cohort_ids_by_person_uuid",
        context=HogQLContext(team_id=team.pk, database=database),
    ).results
    cohort_ids_from_cohortperson = [row[0] for row in res]
    cohorts = Cohort.objects.filter(deleted=False, team_id=team.pk, pk__in=cohort_ids_from_cohortperson)
    values_list_result = cohorts.values_list("id", "version")
    id_latest_version_map = dict(values_list_result)
    cohort_ids = []
    for row in res:
        cohort_id_from_cohortperson = row[0]
        version_from_cohortperson = row[1]
        latest_version = id_latest_version_map.get(cohort_id_from_cohortperson)
        if latest_version is None:
            continue
        if latest_version != version_from_cohortperson:
            continue
        cohort_ids.append(cohort_id_from_cohortperson)
    return cohort_ids


def _get_static_cohort_ids_by_person_uuid(uuid: str, team: Team, database: Database) -> list[int]:
    # Deferred: posthog.hogql.query reaches posthog.models.property.util, which imports this module.
    from posthog.hogql.query import execute_hogql_query  # noqa: PLC0415

    tag_queries(product=ProductKey.COHORTS, name="get_static_cohort_ids_by_person_uuid", feature=Feature.COHORT)
    res = execute_hogql_query(
        "SELECT DISTINCT cohort_id FROM static_cohort_people WHERE person_id = {person_id} LIMIT {limit}",
        placeholders={
            "person_id": ast.Constant(value=uuid),
            "limit": ast.Constant(value=MAX_SELECT_RETURNED_ROWS),
        },
        team=team,
        query_type="get_static_cohort_ids_by_person_uuid",
        context=HogQLContext(team_id=team.pk, database=database),
    ).results
    return [row[0] for row in res]


def get_all_cohort_ids_by_person_uuid(uuid: str, team: Team) -> list[int]:
    with tags_context(team_id=team.pk):
        # Both lookups run per request, so build the team's HogQL database once and share it.
        # Each execute_hogql_query call would otherwise build its own, and the build cost
        # scales with the team's warehouse size.
        database = Database.create_for(team=team)
        cohort_ids = _get_cohort_ids_by_person_uuid(uuid, team, database)
        static_cohort_ids = _get_static_cohort_ids_by_person_uuid(uuid, team, database)
    return [*cohort_ids, *static_cohort_ids]


def get_nested_cohort_ids(cohort: Cohort) -> set[int]:
    """Extract cohort IDs referenced in a cohort's property filters."""
    ids: set[int] = set()
    for prop in cohort.properties.flat:
        if prop.type == "cohort" and not isinstance(prop.value, list):
            try:
                ids.add(int(prop.value))
            except (ValueError, TypeError):
                continue
    return ids


def get_all_cohort_dependencies(
    cohort: Cohort,
    using_database: str = "default",
    seen_cohorts_cache: Optional[dict[int, CohortOrEmpty]] = None,
    stop_traversal_at_static: bool = False,
) -> list[Cohort]:
    """
    Return cohorts referenced by this cohort, recursively.

    When stop_traversal_at_static is True, a static root cohort returns no dependencies.
    Static nested cohorts are still returned, but their own dependencies are not traversed.
    """

    if seen_cohorts_cache is None:
        seen_cohorts_cache = {}

    if stop_traversal_at_static and cohort.is_static:
        return []

    cohorts = []
    seen_cohort_ids = set()
    seen_cohort_ids.add(cohort.id)

    queue = list(get_nested_cohort_ids(cohort))

    while queue:
        cohort_id = queue.pop()
        try:
            if cohort_id in seen_cohorts_cache:
                current_cohort = seen_cohorts_cache[cohort_id]
                if not current_cohort:
                    continue
            else:
                current_cohort = Cohort.objects.db_manager(using_database).get(
                    pk=cohort_id, team_id=cohort.team_id, deleted=False
                )
                seen_cohorts_cache[cohort_id] = current_cohort
            if current_cohort.id not in seen_cohort_ids:
                cohorts.append(current_cohort)
                seen_cohort_ids.add(current_cohort.id)

                if not (stop_traversal_at_static and current_cohort.is_static):
                    queue.extend(get_nested_cohort_ids(current_cohort))

        except Cohort.DoesNotExist:
            seen_cohorts_cache[cohort_id] = ""
            continue

    return cohorts


def cohorts_evaluated_for_flags(
    cohort: Cohort, seen_cohorts_cache: dict[int, CohortOrEmpty] | None = None
) -> list[Cohort]:
    """The cohort and the cohorts it includes whose criteria a feature flag that targets it evaluates.

    A static cohort holds a materialised person list, so its stored criteria are inert, and neither they nor the
    cohorts they include are evaluated. The flag engine's dependency extraction skips them the same way.
    """
    return [
        each
        for each in [
            cohort,
            *get_all_cohort_dependencies(cohort, seen_cohorts_cache=seen_cohorts_cache, stop_traversal_at_static=True),
        ]
        if not each.is_static
    ]


def get_all_cohort_dependents(cohort: Cohort, using_database: str = "default") -> list[Cohort]:
    """
    Get all cohorts that reference the given cohort, traversing the full dependent chain.
    For example: if A depends on B, and B depends on C, this returns [A, B] for cohort C.
    This is the reverse traversal of get_dependency_cohorts.
    """
    cohorts: list[int] = []
    seen_cohort_ids: set[int] = {cohort.id}
    queue: list[int] = [cohort.id]

    while queue:
        cohort_id = queue.pop()

        for related_id in get_cohort_dependents(cohort_id):
            if related_id not in seen_cohort_ids:
                queue.append(related_id)
                seen_cohort_ids.add(related_id)

        if cohort_id != cohort.id:
            cohorts.append(cohort_id)

    try:
        dependent_cohorts = Cohort.objects.db_manager(using_database).filter(id__in=cohorts, deleted=False).all()
        return list(dependent_cohorts)
    except Exception as e:
        logger.exception("Failed to fetch cohorts", error=str(e))
    return []


def sort_cohorts_topologically(cohort_ids: set[int], seen_cohorts_cache: dict[int, CohortOrEmpty]) -> list[int]:
    """
    Sorts the given cohorts in an order where cohorts with no dependencies are placed first,
    followed by cohorts that depend on the preceding ones. It ensures that each cohort in the sorted list
    only depends on cohorts that appear earlier in the list.
    """

    if not cohort_ids:
        return []

    dependency_graph: dict[int, list[int]] = {}
    seen = set()

    # build graph (adjacency list)
    def traverse(cohort: Cohort) -> None:
        # add parent
        dependency_graph[cohort.id] = []
        for prop in cohort.properties.flat:
            if prop.type == "cohort" and not isinstance(prop.value, list):
                # Legacy and malformed filters can hold non-numeric values like "all"; skip them so one bad cohort can't fail the sort.
                try:
                    child_id = int(prop.value)
                except (ValueError, TypeError):
                    continue
                # add child
                dependency_graph[cohort.id].append(child_id)

                neighbor_cohort = seen_cohorts_cache.get(child_id)
                if not neighbor_cohort:
                    continue

                if cohort.id not in seen:
                    seen.add(cohort.id)
                    traverse(neighbor_cohort)

    for cohort_id in cohort_ids:
        cohort = seen_cohorts_cache.get(int(cohort_id))
        if not cohort:
            continue
        traverse(cohort)

    # post-order DFS (children first, then the parent)
    def dfs(node, seen, sorted_arr):
        neighbors = dependency_graph.get(node, [])
        for neighbor in neighbors:
            if neighbor not in seen:
                dfs(neighbor, seen, sorted_arr)
        if seen_cohorts_cache.get(node):
            sorted_arr.append(int(node))
        seen.add(node)

    sorted_cohort_ids: list[int] = []
    seen = set()
    for cohort_id in cohort_ids:
        if cohort_id not in seen:
            seen.add(cohort_id)
            dfs(cohort_id, seen, sorted_cohort_ids)

    return sorted_cohort_ids


def cohort_filters_have_values(filters_dict: dict | None) -> bool:
    """Check whether a cohort filters dict contains at least one filter criterion."""
    properties = filters_dict.get("properties") if isinstance(filters_dict, dict) else None
    values = properties.get("values") if isinstance(properties, dict) else None
    return isinstance(values, list) and len(values) > 0


def insert_actors_into_cohort_by_query(
    cohort: Cohort,
    query: str,
    params: dict[str, Any],
    context: HogQLContext,
    *,
    team_id: int,
    replace_marker: datetime | None = None,
) -> int:
    """Insert the query's actors into person_static_cohort and return how many rows were written.

    With ``replace_marker``, every match is inserted at that ``_timestamp`` as a quorum write, so the
    sequentially consistent reads that follow see all of it. Without it, only people who aren't members
    yet are inserted, at the current time.
    """
    tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT)
    base_settings: dict[str, Any] = {
        **COHORT_QUERY_TIMEOUT_SETTINGS,
        **COHORT_QUERY_SPILL_SETTINGS,
        # A SELECT compiled from cohort filters arrives without its SETTINGS clause (hogql_cohort_subquery_sql
        # trims it so the query can be embedded), so the native read settings travel on the INSERT.
        **events_read_settings(context.uses_new_events_schema()),
    }
    if context.cap_flag_call_memory:
        cap_flag_call_memory_settings(base_settings)
    if replace_marker is not None:
        formatted_sql = INSERT_COHORT_ALL_PEOPLE_FOR_REPLACE.format(
            cohort_table=PERSON_STATIC_COHORT_TABLE, query=query
        )
        insert_params: dict[str, Any] = {
            "cohort_id": cohort.pk,
            "_timestamp": replace_marker,
            "team_id": team_id,
            "_offset": REPLACE_ROW_OFFSET,
            **context.values,
            **params,
        }
        # Flush Distributed writes from a satellite cluster synchronously so quorum reads on data see every row.
        insert_settings: dict[str, Any] = {
            **base_settings,
            **REPLACE_INSERT_QUORUM_SETTINGS,
            "insert_distributed_sync": 1,
        }
        # With insert_quorum_parallel=0, code 286 fails before writing anything, so retrying in place cannot
        # duplicate rows. Code 319 (unknown insert status) is deliberately not retried here because a part may have
        # committed; letting it reach the task retry mints a fresh marker instead.
        written = _retry_on_clickhouse_code(
            lambda: sync_execute(
                formatted_sql,
                insert_params,
                settings=insert_settings,
                workload=Workload.OFFLINE,
                ch_user=ClickHouseUser.COHORTS,
                team_id=team_id,
            ),
            code=CLICKHOUSE_QUORUM_LOCKED_CODE,
            waits=REPLACE_INSERT_QUORUM_LOCK_RETRY_WAITS_SECONDS,
        )
    else:
        # Rows a replace removes, or rows a failed first replace left before cleanup, can linger until ClickHouse
        # deletes them. An append must not read them as membership, or it would skip inserting a person the delete
        # then removes.
        membership_sql, kept_params = static_cohort_membership_filter(
            cohort.last_replace_marker, cohort.last_replace_floor
        )
        kept_filter = f" AND {membership_sql}"
        formatted_sql = INSERT_COHORT_ALL_PEOPLE_THROUGH_PERSON_ID.format(
            cohort_table=PERSON_STATIC_COHORT_TABLE, query=query, kept_filter=kept_filter
        )
        insert_params = {
            **kept_params,
            "cohort_id": cohort.pk,
            "_timestamp": population_timestamp_now(),
            "team_id": team_id,
            **context.values,
            **params,
        }
        written = sync_execute(
            formatted_sql,
            insert_params,
            settings=base_settings,
            workload=Workload.OFFLINE,
            ch_user=ClickHouseUser.COHORTS,
            team_id=team_id,
        )
    # sync_execute returns the written row count for an insert that wrote rows, and an empty result otherwise.
    return written if isinstance(written, int) else 0


def insert_cohort_query_actors_into_ch(cohort: Cohort, *, team: Team, replace_marker: datetime | None = None) -> int:
    # SECURITY-SENSITIVE: background population from the cohort's saved source query, with no
    # acting user - the query was run by its author when they created the cohort from it.
    context = HogQLContext(enable_select_queries=True, team_id=team.id, bypass_warehouse_access_control=True)
    query = print_cohort_hogql_query(cohort, context, team=team)
    return insert_actors_into_cohort_by_query(
        cohort, query, {}, context, team_id=team.id, replace_marker=replace_marker
    )


def build_static_cohort_filters_query(cohort: Cohort, *, team: Team) -> tuple[str, dict[str, Any], HogQLContext]:
    # Compile the cohort's criteria (cohort.properties) to ClickHouse SQL. The cohort is static, but
    # it's being populated for the first time, so we evaluate the criteria rather than reading the
    # (still-empty) static cohort table — HogQLCohortQuery builds from cohort.properties regardless of is_static.
    # SECURITY-SENSITIVE: background population of a saved, team-owned definition with no acting
    # user - warehouse and property access are enforced when the definition is saved (CohortSerializer).
    cohort_query, hogql_context = hogql_cohort_subquery_sql(
        cohort, team=team, bypass_warehouse_access_control=True, bypass_property_access_control=True
    )

    # Params live on hogql_context.values, which the consumer already spreads — pass {} to avoid spreading twice.
    return f"SELECT id AS actor_id FROM ({cohort_query})", {}, hogql_context


def insert_cohort_filter_actors_into_ch(cohort: Cohort, *, team: Team) -> int:
    query, params, context = build_static_cohort_filters_query(cohort, team=team)
    return insert_actors_into_cohort_by_query(cohort, query, params, context, team_id=team.id)


def insert_cohort_people_into_pg(
    cohort: Cohort,
    *,
    team_id: int,
    min_rows: int = 0,
    written_since: str | None = None,
    replace_marker: datetime | None = None,
    replace_floor: datetime | None = None,
    on_pg_write: Callable[[], None] | None = None,
    still_current: Callable[[], bool] | None = None,
) -> None:
    """Copy the cohort's ClickHouse rows to Postgres.

    `min_rows` is how many rows the caller just wrote to ClickHouse. Each query can land on a different replica, and
    a replica that has not received the write yet reads as a smaller cohort, so the copy repeats until it has seen them.
    `written_since` is a `_timestamp` from before that write. Only rows at or after it count, because a cohort's
    existing members can otherwise reach `min_rows` on a replica that has none of the new rows. Passing it also
    clears the removal marks of the members those rows add back, so a repair, which must keep the marks, leaves it out.

    With ``replace_marker``, the copy reads with sequential consistency and copies the rows the replace
    keeps (``REPLACE_KEEPS_ROW``): this attempt's rows at the marker, and members added at or after
    ``replace_floor``. Only the rows at the marker count toward ``min_rows``. The stored marker is checked
    before each page. A newer replace attempt makes this raise ``PopulationSuperseded`` before it writes
    another page. ``still_current`` is checked before each page read when provided, raising
    ``ReconcileSuperseded`` when false.
    """

    for wait_seconds in (*STATIC_COHORT_READ_BACK_WAITS_SECONDS, None):
        new_rows_read, any_counted_resolved = _copy_static_cohort_rows_to_pg(
            cohort,
            team_id=team_id,
            written_since=written_since,
            replace_marker=replace_marker,
            replace_floor=replace_floor,
            on_pg_write=on_pg_write,
            still_current=still_current,
        )
        if new_rows_read >= min_rows:
            # ClickHouse can hold non-empty rows whose UUIDs do not correspond to any Person in Postgres.
            # Require at least one resolved counted person before pruning so Postgres keeps existing members
            # and any post-request adds.
            if replace_marker is not None and not any_counted_resolved:
                raise PopulationEmptyResult(f"Cohort {cohort.pk}: the replace query matched no persons")
            return
        if wait_seconds is None:
            raise StaticCohortReadBackIncomplete(
                f"Read {new_rows_read} of {min_rows} rows written to static cohort {cohort.pk}"
            )
        time.sleep(wait_seconds)


CH_PAGE_SIZE = 10_000


def _copy_static_cohort_rows_to_pg(
    cohort: Cohort,
    *,
    team_id: int,
    written_since: str | None,
    replace_marker: datetime | None = None,
    replace_floor: datetime | None = None,
    on_pg_write: Callable[[], None] | None = None,
    still_current: Callable[[], bool] | None = None,
) -> tuple[int, bool]:
    """Copy kept rows to Postgres and return ``(counted_rows_read, any_counted_resolved)``.

    A replace copies the rows it keeps (``REPLACE_KEEPS_ROW``): this attempt's rows and the members added since
    ``replace_floor``, the request time. It counts only this attempt's rows, which carry the marker, and tracks
    whether at least one of those counted rows resolved to a person in Postgres.
    """
    from posthog.helpers.batch_iterators import CursorBatchIterator

    from products.cohorts.backend.static_reconciliation import clear_static_cohort_member_removals_written_after

    tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT)
    # A replace reads the rows it keeps. An append after a replace reads the rows that replace kept: the ones it
    # removes can linger until its ClickHouse delete applies, and copying them would put pruned members back.
    keep_marker = replace_marker if replace_marker is not None else cohort.last_replace_marker
    keep_floor = (
        (replace_floor or replace_marker)
        if replace_marker is not None
        else (cohort.last_replace_floor or cohort.last_replace_marker)
    )
    kept, kept_params = static_cohort_membership_filter(keep_marker, keep_floor)
    counted = (
        "_offset = %(replace_offset)s AND _timestamp = %(marker)s"
        if replace_marker is not None
        else "_timestamp >= %(counted_since)s"
    )
    read_settings: dict[str, Any] = {}
    if replace_marker is not None:
        read_settings |= REPLACE_READ_SETTINGS
    counted_since = written_since or "1970-01-01 00:00:00"
    new_rows_read = 0
    exhausted = False
    any_counted_resolved = False

    # Pages are read in the sort key's order with a plain LIMIT, and both the keep rule and the grouping by person
    # happen here, not in ClickHouse. A GROUP BY reads from its cursor to the end of the cohort on every page, and
    # filtering rows does the same when older rows sit in their own part whose rows are all filtered out, forcing an
    # in-order scan to the end before merging. Either way the copy's reads grow with the square of the cohort's
    # size. Unfiltered, every part's read stops at the limit. A full page holds back its last person, whose rows
    # may continue on the next page, and the next page starts at that person.
    def fetch_batch(cursor: str, batch_size: int) -> tuple[list[tuple[str, bool]], str]:
        while not exhausted:
            persons, cursor = _read_page(cursor, batch_size)
            if persons:
                return persons, cursor
        return [], cursor

    def _read_page(cursor: str, batch_size: int) -> tuple[list[tuple[str, bool]], str]:
        nonlocal new_rows_read, exhausted
        if replace_marker is not None:
            require_current_population_marker(cohort.pk, replace_marker)
        if still_current is not None and not still_current():
            raise ReconcileSuperseded(cohort.pk)
        # Tagged per page, because the batch writer between pages may retag.
        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT, query_type="static_cohort_sync_page")

        def _query_page() -> Any:
            # nosemgrep: clickhouse-fstring-param-audit - table name from constant, values parameterized
            with _static_cohort_data_route():
                return sync_execute(
                    f"SELECT person_id, {kept}, {counted}, toUnixTimestamp(_timestamp) FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s AND person_id >= %(cursor)s ORDER BY person_id LIMIT %(limit)s",
                    {
                        "cohort_id": cohort.pk,
                        "team_id": team_id,
                        "cursor": cursor,
                        "limit": batch_size,
                        "counted_since": counted_since,
                        **kept_params,
                    },
                    settings=read_settings,
                    # Pinned to the data cluster while keeping team_id so settings, query tags, and kill switches still apply.
                    workload=Workload.OFFLINE,
                    ch_user=ClickHouseUser.COHORTS,
                    team_id=team_id,
                )

        rows = _retry_quorum_read(_query_page) if replace_marker is not None else _query_page()
        if not rows:
            exhausted = True
            return [], cursor
        # Per person: whether any row is one to keep, whether any kept row counts toward the caller's min_rows,
        # and the newest unix timestamp among kept rows so populations can clear older removal marks.
        by_person: dict[str, tuple[bool, bool, int]] = {}
        for person_id, is_kept, is_counted, written_at in rows:
            key = str(person_id)
            was_kept, was_counted, prev_written_at = by_person.get(key, (False, False, 0))
            row_kept = bool(is_kept)
            by_person[key] = (
                was_kept or row_kept,
                was_counted or (row_kept and bool(is_counted)),
                max(prev_written_at, int(written_at)) if row_kept else prev_written_at,
            )
        persons = list(by_person)
        if len(rows) < batch_size:
            exhausted = True
        elif len(persons) > 1:
            cursor = persons.pop()
        else:
            # A person has a handful of rows, so one filling a whole page means something else is wrong.
            raise RuntimeError(f"A page of {batch_size} rows held only one person of static cohort {cohort.pk}")
        kept_persons = [person for person in persons if by_person[person][0]]
        if (written_since is not None or replace_marker is not None) and kept_persons:
            clear_static_cohort_member_removals_written_after(
                cohort_id=cohort.pk,
                written_at={person: by_person[person][2] for person in kept_persons},
            )
        page_items = [(person, by_person[person][1]) for person in kept_persons]
        new_rows_read += sum(1 for _, is_counted in page_items if is_counted)
        return page_items, cursor

    def insert_batch(batch: list[tuple[str, bool]]) -> None:
        nonlocal any_counted_resolved
        person_uuids = [person_uuid for person_uuid, _ in batch]
        counted_in_batch = {_normalize_uuid(person_uuid) for person_uuid, is_counted in batch if is_counted}
        id_uuid_pairs = cohort._resolve_person_batch(person_uuids, team_id=team_id)
        resolved = {_normalize_uuid(person_uuid) for _, person_uuid in id_uuid_pairs}
        # Only this attempt's own rows call on_pg_write, and before the Postgres write lands so a worker
        # kill right after the write still sees the flag set. Copying a member who was added since the
        # request (or a batch whose replace UUIDs did not resolve) does not set it.
        if resolved & counted_in_batch and on_pg_write is not None:
            on_pg_write()
        cohort._insert_resolved_batch(id_uuid_pairs, insert_in_clickhouse=False, team_id=team_id)
        if not any_counted_resolved and (resolved & counted_in_batch):
            any_counted_resolved = True

    batch_iterator = CursorBatchIterator(
        fetch_batch, CH_PAGE_SIZE, initial_cursor="00000000-0000-0000-0000-000000000001"
    )
    # raise_on_error hands a partial sync to the caller instead of reporting success, which is
    # what lets the population tasks retry it. The caller also owns the cohort's state: a pass that
    # read too few rows must not mark it finished while another pass is coming.
    cohort._insert_users_list_with_batching(
        batch_iterator,
        insert_in_clickhouse=False,
        team_id=team_id,
        raise_on_error=True,
        save_state=False,
        insert_batch=insert_batch,
    )
    return new_rows_read, any_counted_resolved


# ── Static population replace: marker and fence ──────────────────────

# Quorum is 1 on the single-node ClickHouse used in tests and local dev, where 'auto' waits for a
# replica that never answers. Production waits for a majority. The timeout is explicit because the
# server default is ten minutes; a replace inserts one large part, so it gets a minute, not seconds.
REPLACE_INSERT_QUORUM_SETTINGS: dict[str, Any] = {
    "insert_quorum": 1 if settings.TEST or settings.DEBUG else "auto",
    "insert_quorum_parallel": 0,
    "insert_quorum_timeout": 60_000,
}
# Adds use a short quorum timeout so a slow replica returns a retryable 503 inside Node's 15 s abort window.
ADD_INSERT_QUORUM_SETTINGS: dict[str, Any] = {
    **REPLACE_INSERT_QUORUM_SETTINGS,
    "insert_quorum_timeout": 2_000,
}
# Reads of a replace's rows must see the whole quorum insert. A replica that is behind fails the read
# instead of returning a partial set, which the task retries rather than pruning on.
REPLACE_READ_SETTINGS: dict[str, Any] = {"select_sequential_consistency": 1}

# How far ahead of this host's clock an existing _timestamp may be before minting gives up. Hosts run
# NTP, so a larger gap is a clock fault, and waiting it out would stall the worker.
MAX_MARKER_CLOCK_SKEW_SECONDS = 5
# A manual add or append stamped on a host whose clock is slightly behind the claim host can carry a timestamp
# a few seconds before population_claimed_at, so the floor subtracts that skew budget.
REPLACE_FLOOR_CLOCK_MARGIN = timedelta(seconds=MAX_MARKER_CLOCK_SKEW_SECONDS)


class PopulationSuperseded(Exception):
    """A newer replace attempt stored its own marker on the cohort, so this attempt must stop without writing anything."""

    def __init__(self, cohort_id: int):
        super().__init__(f"A newer population attempt owns cohort {cohort_id}")
        self.cohort_id = cohort_id


class ReconcileSuperseded(Exception):
    """A replace claimed or updated the cohort during a membership repair, so the repair must stop."""

    def __init__(self, cohort_id: int):
        super().__init__(f"A replace superseded static cohort {cohort_id} reconciliation")
        self.cohort_id = cohort_id


class PopulationMarkerClockSkew(Exception):
    """The cohort holds rows stamped too far ahead of this host's clock to mint a marker after them."""


class PopulationEmptyResult(Exception):
    """A replace query matched nobody, so the run stops before the prune and the cohort keeps its members.

    A refused run, not a system fault, so not sent to error tracking: the run isn't retried, because the same query matches nobody again.
    """


class PopulationClaimIncomplete(Exception):
    """A replace run has no ``population_claimed_at``, so computing the floor could prune concurrent adds."""


class ReplaceDisabled(Exception):
    """The static cohort replace feature flag was turned off before the replace changed membership."""


class StaticCohortQuorumLocked(Exception):
    """Another ClickHouse quorum insert held the static cohort table lock past the add retry budget."""


def is_static_cohort_replace_enabled(team: Team) -> bool:
    """Whether static cohort replace is enabled for ``team``; fails closed on flag-lookup errors."""
    from posthog.ph_client import get_feature_flag_or_none

    return (
        get_feature_flag_or_none(
            "static-cohort-replace-on-recalc",
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.uuid)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": team.id, "uuid": str(team.uuid)},
            },
            send_feature_flag_events=False,
        )
        is True
    )


def population_timestamp_now() -> datetime:
    """The current time as a UTC whole second, the precision of person_static_cohort._timestamp."""
    return timezone.now().astimezone(UTC).replace(microsecond=0)


def _as_utc(value: datetime) -> datetime:
    # ClickHouse returns DateTime values without a timezone, in the server's timezone, which is UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def population_marker_is_current(cohort_id: int, marker: datetime) -> bool:
    """Whether ``marker`` is still the stored replace marker, read from the primary database."""
    return Cohort.objects.filter(pk=cohort_id, population_marker=marker).exists()


def require_current_population_marker(cohort_id: int, marker: datetime) -> None:
    """Raise ``PopulationSuperseded`` unless ``marker`` is still the stored replace marker."""
    if not population_marker_is_current(cohort_id, marker):
        raise PopulationSuperseded(cohort_id)


def _static_cohort_data_route() -> AbstractContextManager[None]:
    """Pin ``person_static_cohort`` operations to the data cluster without dropping ``team_id``."""
    return events_route_scope(HogQLQueryModifiers(useNewEventsSchema=False))


def mint_population_marker(cohort: Cohort, *, team_id: int) -> datetime | None:
    """Store a new replace marker on the cohort and return it, or None when another attempt changed the stored marker first.

    The marker is later than every row the cohort already holds and than the marker it replaces, and
    never ahead of the wall clock. The compare-and-set against the value this attempt read means only
    one attempt can own the cohort at a time.
    """
    stored = cohort.population_marker

    def _read_max_timestamp() -> Any:
        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT, query_type="static_cohort_replace_mint_marker")
        # nosemgrep: clickhouse-fstring-param-audit - table name from constant, values parameterized
        with _static_cohort_data_route():
            return sync_execute(
                f"SELECT max(_timestamp) FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s",
                {"team_id": team_id, "cohort_id": cohort.pk},
                settings=REPLACE_READ_SETTINGS,
                workload=Workload.OFFLINE,
                ch_user=ClickHouseUser.COHORTS,
                team_id=team_id,
            )

    rows = _retry_quorum_read(_read_max_timestamp)
    # The run's first marker joins the bound: after a sweep reset clears the stored marker, an attempt on a host with
    # a slower clock must not mint below it, or the cleanup that deletes from it would miss this attempt's rows.
    mint_after = max(
        (
            _as_utc(ts)
            for ts in (rows[0][0] if rows else None, stored, cohort.population_first_marker)
            if ts is not None
        ),
        default=None,
    )

    marker = population_timestamp_now()
    if mint_after is not None and marker <= mint_after:
        wait_seconds = (mint_after - marker).total_seconds() + 1
        if wait_seconds > MAX_MARKER_CLOCK_SKEW_SECONDS:
            raise PopulationMarkerClockSkew(
                f"Cohort {cohort.pk} holds rows stamped {wait_seconds:.0f}s ahead of this host's clock"
            )
        time.sleep(wait_seconds)
        marker = population_timestamp_now()
        if marker <= mint_after:
            raise PopulationMarkerClockSkew(
                f"Cohort {cohort.pk} could not mint a marker after {mint_after.isoformat()}"
            )

    from django.db.models import F, Value
    from django.db.models.functions import Coalesce

    # filter(field=None) matches NULL, so an unset marker compares the same way as a set one.
    owned = Cohort.objects.filter(
        pk=cohort.pk, pending_population_mode=CohortPopulationMode.REPLACE, population_marker=stored
    )
    if not owned.update(
        population_marker=marker,
        population_first_marker=Coalesce(F("population_first_marker"), Value(marker)),
    ):
        return None
    cohort.population_marker = marker
    # Read back what Coalesce kept, so the instance can't diverge from the row.
    cohort.refresh_from_db(fields=["population_first_marker"])
    return marker


def _owned_population_run(
    cohort: Cohort, *, marker: datetime | None, mode: str | None, claimed_at: datetime | None
) -> QuerySet[Cohort]:
    return Cohort.objects.filter(
        pk=cohort.pk,
        population_marker=marker,
        pending_population_mode=mode,
        population_claimed_at=claimed_at,
    )


def owns_population_run(
    cohort: Cohort, *, marker: datetime | None, mode: str | None, claimed_at: datetime | None
) -> bool:
    """Whether ``mode``, ``marker`` and ``claimed_at`` are still the stored ones, so no newer claim or attempt replaced them.

    A newer claim stamps its own ``population_claimed_at``, and a newer attempt mints its own marker. Nothing is cleared here.
    """
    return _owned_population_run(cohort, marker=marker, mode=mode, claimed_at=claimed_at).exists()


def clear_population_run_fields(
    cohort: Cohort,
    *,
    marker: datetime | None,
    mode: str | None,
    claimed_at: datetime | None,
    state: dict[str, Any],
    finished_replace: tuple[datetime, datetime] | None = None,
) -> bool:
    """Release the run: clear its fields and write ``state`` in one update, if ``mode``, ``marker`` and ``claimed_at`` are still stored.

    One update means no reader ever sees ``is_calculating`` still set while the run fields are already cleared, so
    the stuck sweep can't release the cohort in between and redispatch the run as an append. Returns False, writing
    nothing, when a newer claim or attempt, or a sweep reset, replaced them. A run with both mode and marker NULL
    never claimed: it has no fields to clear, and ``state`` is written unconditionally, as it always was.
    """
    if marker is None and mode is None:
        Cohort.objects.filter(pk=cohort.pk).update(**state)
        return True
    owned = _owned_population_run(cohort, marker=marker, mode=mode, claimed_at=claimed_at)
    # A replace that finished records its marker and floor in the same update, so appends and adds ignore the
    # rows it removes from the moment it stops owning the cohort.
    finished = (
        {"last_replace_marker": finished_replace[0], "last_replace_floor": finished_replace[1]}
        if finished_replace is not None
        else {}
    )
    if not owned.update(**PENDING_POPULATION_CLEARED, **finished, **state):
        return False
    for field, value in {**PENDING_POPULATION_CLEARED, **finished}.items():
        setattr(cohort, field, value)
    return True


# ── Static population replace: prune ─────────────────────────────────

# Members are listed from Postgres this many at a time.
PRUNE_PAGE_SIZE = 5_000
# The prune checks ClickHouse once per this many members, not once per page: each check reads the cohort's rows,
# so checking every page makes the prune's cost grow with the square of the cohort's size. 50,000 uuids is about
# 2 MB of query text, inside the client's 8 MB limit.
REPLACE_PRUNE_CHECK_BATCH = 50_000
# Stale members are deleted in chunks of this many, under the delete RPC's cap of 10,000 ids.
PRUNE_DELETE_CHUNK = 5_000
# An add that read the cohort's mode before the replace claim landed writes a buffered row, not a quorum write,
# so that row can reach a replica after the prune read it. The prune waits this long before re-checking what
# it removed. The repo has observed sub-second lag between replicas; tests and local dev run one node.
REPLACE_PRUNE_SETTLE_SECONDS = 0 if settings.TEST or settings.DEBUG else 1
# The removed members waiting for that re-check. One wait then covers many pages, not one wait per page,
# and memory stays bounded: 50,000 (id, uuid) pairs is a few megabytes.
REPLACE_PRUNE_SETTLE_BATCH = 50_000


def _cohort_member_id_pages(cohort_id: int, *, page_size: int, read_options: Any = None) -> Iterator[list[int]]:
    """Yield the cohort's Postgres member ids a page at a time.

    The RPC has no team_id, so callers check that the cohort belongs to the team first.
    """
    from posthog.personhog_client.client import get_personhog_client, personhog_call
    from posthog.personhog_client.proto import ListCohortMemberIdsRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    cursor = 0
    while True:
        request = ListCohortMemberIdsRequest(
            cohort_id=cohort_id, cursor=cursor, limit=page_size, read_options=read_options
        )
        resp = personhog_call("list_cohort_member_ids", functools.partial(client.list_cohort_member_ids, request))
        if resp.person_ids:
            yield list(resp.person_ids)
        # The cursor is the last person id served, so deleting members behind it skips nobody.
        if resp.next_cursor == 0:
            return
        cursor = resp.next_cursor


def _uuids_with_kept_rows(
    cohort_id: int, team_id: int, person_uuids: list[str], marker: datetime, *, floor: datetime
) -> set[str]:
    """The persons among ``person_uuids`` that have a row the replace keeps (``REPLACE_KEEPS_ROW``)."""
    if not person_uuids:
        return set()

    def _read_present_uuids() -> Any:
        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT, query_type="static_cohort_replace_membership")
        # nosemgrep: clickhouse-fstring-param-audit - table name from constant, values parameterized
        with _static_cohort_data_route():
            return sync_execute(
                f"SELECT DISTINCT person_id FROM {PERSON_STATIC_COHORT_TABLE} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s AND {REPLACE_KEEPS_ROW} AND person_id IN %(person_uuids)s",
                {
                    "team_id": team_id,
                    "cohort_id": cohort_id,
                    "person_uuids": person_uuids,
                    **replace_keeps_row_params(marker, floor=floor),
                },
                settings=REPLACE_READ_SETTINGS,
                workload=Workload.OFFLINE,
                ch_user=ClickHouseUser.COHORTS,
                team_id=team_id,
            )

    rows = _retry_quorum_read(_read_present_uuids)
    return {str(row[0]) for row in rows}


def _restore_members_whose_rows_arrived(
    cohort: Cohort,
    *,
    team_id: int,
    marker: datetime,
    removed: dict[int, str],
    last_delete_at: float,
    floor: datetime,
) -> int:
    """Re-check the removed members once the settle time has passed since the last delete, restore
    any whose kept row has arrived since, and return how many were restored."""
    remaining = REPLACE_PRUNE_SETTLE_SECONDS - (time.monotonic() - last_delete_at)
    if remaining > 0:
        time.sleep(remaining)
    restored_total = 0
    pairs = list(removed.items())
    for start in range(0, len(pairs), PRUNE_PAGE_SIZE):
        chunk = dict(pairs[start : start + PRUNE_PAGE_SIZE])
        arrived = _uuids_with_kept_rows(cohort.pk, team_id, list(chunk.values()), marker, floor=floor)
        if not arrived:
            continue
        require_current_population_marker(cohort.pk, marker)
        restored = [person_id for person_id, person_uuid in chunk.items() if person_uuid in arrived]
        insert_cohort_members(team_id, cohort.pk, restored, cohort.version)
        restored_total += len(restored)
    return restored_total


def _member_id_batches(team_id: int, cohort_id: int) -> Iterator[list[int]]:
    """Group the cohort's primary-read member pages into batches of about ``REPLACE_PRUNE_CHECK_BATCH`` ids."""
    from posthog.personhog_client import consistency_to_read_options

    if not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        raise CohortOwnershipMismatch(f"Cohort {cohort_id} does not belong to team {team_id}")
    batch: list[int] = []
    for page in _cohort_member_id_pages(
        cohort_id, page_size=PRUNE_PAGE_SIZE, read_options=consistency_to_read_options("strong")
    ):
        batch.extend(page)
        if len(batch) >= REPLACE_PRUNE_CHECK_BATCH:
            yield batch
            batch = []
    if batch:
        yield batch


def prune_members_absent_from_replace(cohort: Cohort, *, team_id: int, marker: datetime, floor: datetime) -> int:
    """Remove every Postgres member the replace doesn't keep, and return how many were removed.

    A member is removed only when it resolves to a person and that person has no ClickHouse row the replace
    keeps (``REPLACE_KEEPS_ROW``): a row this attempt wrote, or a row added since the request. Members are
    checked in batches of ``REPLACE_PRUNE_CHECK_BATCH`` and deleted in chunks of ``PRUNE_DELETE_CHUNK``.

    The removed members are checked again once the settle time has passed since the last delete, and
    any whose row has arrived since are restored: an add that read the cohort's mode before the replace
    claim landed isn't a quorum write, so its row can
    reach the replica after the prune read it. The re-check runs once per settle batch, not once per
    page. It only ever restores people this prune removed, so it can't bring back a member a manual
    remove deleted while that remove's ClickHouse mutation is still pending.
    """
    from posthog.models.person.util import get_person_uuids_by_ids

    removed_total = 0
    awaiting_recheck: dict[int, str] = {}
    last_delete_at = 0.0
    for batch in _member_id_batches(team_id, cohort.pk):
        require_current_population_marker(cohort.pk, marker)
        # An id that doesn't resolve is left out, so the prune keeps it.
        uuids_by_id = get_person_uuids_by_ids(team_id, batch, concurrency=4)
        present = _uuids_with_kept_rows(cohort.pk, team_id, list(uuids_by_id.values()), marker, floor=floor)
        stale_items = [(person_id, uuid_) for person_id, uuid_ in uuids_by_id.items() if uuid_ not in present]
        for start in range(0, len(stale_items), PRUNE_DELETE_CHUNK):
            chunk = dict(stale_items[start : start + PRUNE_DELETE_CHUNK])
            require_current_population_marker(cohort.pk, marker)
            delete_cohort_members_by_person_ids(team_id, cohort.pk, list(chunk))
            last_delete_at = time.monotonic()
            removed_total += len(chunk)
            awaiting_recheck.update(chunk)
            if len(awaiting_recheck) < REPLACE_PRUNE_SETTLE_BATCH:
                continue
            removed_total -= _restore_members_whose_rows_arrived(
                cohort,
                team_id=team_id,
                marker=marker,
                removed=awaiting_recheck,
                last_delete_at=last_delete_at,
                floor=floor,
            )
            awaiting_recheck = {}
    if awaiting_recheck:
        removed_total -= _restore_members_whose_rows_arrived(
            cohort, team_id=team_id, marker=marker, removed=awaiting_recheck, last_delete_at=last_delete_at, floor=floor
        )
    return removed_total


def _static_cohort_delete_settings(*, wait_for_local_replica: bool = False) -> dict[str, str]:
    # Tests delete synchronously for deterministic results. Production deletes asynchronously, to avoid
    # waiting on replicas that are inactive, unless the caller adds people back right after the delete: a queued
    # delete would then remove them when it ran, so it waits for the local replica.
    if settings.TEST:
        return {"mutations_sync": "2", "lightweight_deletes_sync": "2"}
    if wait_for_local_replica:
        return {"mutations_sync": "1", "lightweight_deletes_sync": "1"}
    return {"mutations_sync": "0", "lightweight_deletes_sync": "0"}


def _delete_static_cohort_rows(
    sql: str,
    params: dict[str, Any],
    *,
    cohort_id: int,
    team_id: int,
    name: str,
    query_type: str,
) -> None:
    tag_queries(
        product=ProductKey.COHORTS,
        cohort_id=cohort_id,
        team_id=team_id,
        name=name,
        feature=Feature.COHORT,
        query_type=query_type,
    )
    # The default user, as the manual remove uses: the cohorts user's grants live outside this repo, so its
    # right to delete can't be checked here.
    with _static_cohort_data_route():
        sync_execute(
            sql,
            {"team_id": team_id, "cohort_id": cohort_id, **params},
            settings=_static_cohort_delete_settings(),
            workload=Workload.OFFLINE,
            team_id=team_id,
        )


def prune_stale_static_cohort_rows(cohort_id: int, *, team_id: int, marker: datetime, floor: datetime) -> None:
    """Delete the cohort's ClickHouse rows the replace doesn't keep, in one mutation: rows from before the
    request (``floor``), and the rows the replace's own earlier attempts wrote.

    Scoped by team and cohort, because two cohorts can mint the same marker second.
    """
    _delete_static_cohort_rows(
        DELETE_STALE_STATIC_COHORT_ROWS,
        replace_keeps_row_params(marker, floor=floor),
        cohort_id=cohort_id,
        team_id=team_id,
        name="prune_stale_static_cohort_rows",
        query_type="static_cohort_replace_prune",
    )


def delete_failed_replace_attempt_rows(
    cohort_id: int, *, team_id: int, from_marker: datetime, to_marker: datetime
) -> None:
    """Delete the ClickHouse replace rows a failed replace that never copied into Postgres stamped from ``from_marker`` to ``to_marker``."""
    _delete_static_cohort_rows(
        DELETE_STATIC_COHORT_ROWS_BETWEEN_MARKERS,
        {"from_marker": from_marker, "to_marker": to_marker, "replace_offset": REPLACE_ROW_OFFSET},
        cohort_id=cohort_id,
        team_id=team_id,
        name="delete_failed_replace_attempt_rows",
        query_type="static_cohort_replace_cleanup",
    )


# ── Cohort membership operations (Postgres / personhog) ───────────────


def _check_cohort_membership_via_personhog(person_id: int, cohort_ids: list[int]) -> dict[int, bool]:
    from posthog.personhog_client.client import get_personhog_client
    from posthog.personhog_client.proto import CheckCohortMembershipRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    resp = client.check_cohort_membership(CheckCohortMembershipRequest(person_id=person_id, cohort_ids=cohort_ids))
    membership_by_cohort: dict[int, bool] = {m.cohort_id: m.is_member for m in resp.memberships}
    return {cohort_id: membership_by_cohort.get(cohort_id, False) for cohort_id in cohort_ids}


def check_cohort_membership(team_id: int, person_id: int, cohort_ids: list[int]) -> dict[int, bool]:
    """Return ``{cohort_id: is_member}`` for the given person via personhog.

    Membership for cohorts the person is not in is returned as ``False`` rather
    than being omitted, so callers can index directly by cohort_id.
    """
    from posthog.personhog_client.client import personhog_call

    if not cohort_ids:
        return {}

    from products.cohorts.backend.models.cohort import Cohort

    # Scope cohort_ids to the team via Cohort on the default DB before querying
    # the personhog RPC. The RPC just filters by person_id + cohort_id and does
    # not enforce team ownership, so the tenant boundary has to be applied here.
    # Cohorts belonging to a different team are reported as ``False`` rather than
    # looked up. Same pattern as `posthog.models.team.util.delete_bulky_postgres_data`.
    scoped_cohort_ids = list(Cohort.objects.filter(id__in=cohort_ids, team_id=team_id).values_list("id", flat=True))
    if not scoped_cohort_ids:
        return dict.fromkeys(cohort_ids, False)

    scoped_result = personhog_call(
        "check_cohort_membership",
        lambda: _check_cohort_membership_via_personhog(person_id, scoped_cohort_ids),
    )
    # Expand back to the caller's original cohort_ids; cohorts that were scoped
    # out (not owned by this team) register as non-member.
    return {cohort_id: scoped_result.get(cohort_id, False) for cohort_id in cohort_ids}


def is_person_in_cohort(team_id: int, person_id: int, cohort_id: int) -> bool:
    """Convenience single-cohort variant of ``check_cohort_membership``."""
    return check_cohort_membership(team_id, person_id, [cohort_id]).get(cohort_id, False)


_LIST_COHORT_MEMBER_IDS_PAGE_SIZE = 10_000


def _list_cohort_member_ids_via_personhog(cohort_id: int) -> list[int]:
    return [
        person_id
        for page in _cohort_member_id_pages(cohort_id, page_size=_LIST_COHORT_MEMBER_IDS_PAGE_SIZE)
        for person_id in page
    ]


def list_cohort_member_ids(team_id: int, cohort_id: int) -> list[int]:
    """Return all person IDs belonging to a static cohort via personhog."""

    from products.cohorts.backend.models.cohort import Cohort

    # Validate cohort ownership on the default DB before querying the personhog
    # RPC — the proto has no team_id field, so the tenant boundary is applied here.
    # Same pattern as check_cohort_membership / delete_bulky_postgres_data.
    if not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        return []

    return _list_cohort_member_ids_via_personhog(cohort_id)


# ── Cohort write operations ─────────────────────────────────────────


def _insert_cohort_members_via_personhog(cohort_id: int, person_ids: list[int], version: int | None) -> int:
    from posthog.personhog_client.client import get_personhog_client
    from posthog.personhog_client.proto import InsertCohortMembersRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    resp = client.insert_cohort_members(
        InsertCohortMembersRequest(
            cohort_id=cohort_id,
            person_ids=person_ids,
            version=version,
        )
    )
    return resp.inserted_count


def insert_cohort_members(
    team_id: int,
    cohort_id: int,
    person_ids: list[int],
    version: int | None,
    *,
    _skip_ownership_check: bool = False,
) -> int:
    """Insert person IDs into a static cohort's PG membership table.

    Routes through personhog. Returns the number of newly inserted rows
    (duplicates are skipped).
    """
    from posthog.personhog_client.client import personhog_call

    if not person_ids:
        return 0

    from products.cohorts.backend.models.cohort import Cohort

    if not _skip_ownership_check and not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        return 0

    return personhog_call(
        "insert_cohort_members",
        lambda: _insert_cohort_members_via_personhog(cohort_id, person_ids, version),
    )


def _delete_cohort_member_via_personhog(cohort_id: int, person_id: int) -> bool:
    from posthog.personhog_client.client import get_personhog_client
    from posthog.personhog_client.proto import DeleteCohortMemberRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    resp = client.delete_cohort_member(DeleteCohortMemberRequest(cohort_id=cohort_id, person_id=person_id))
    return resp.deleted


def delete_cohort_member(team_id: int, cohort_id: int, person_id: int) -> bool:
    """Remove a single person from a static cohort's membership via personhog.

    Returns ``True`` if a row was deleted, ``False`` otherwise.
    """
    from posthog.personhog_client.client import personhog_call

    from products.cohorts.backend.models.cohort import Cohort

    if not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        return False

    return personhog_call(
        "delete_cohort_member",
        lambda: _delete_cohort_member_via_personhog(cohort_id, person_id),
    )


_GET_PERSONS_MAX_IDS = 250
_REMOVE_MEMBERS_CHUNK_SIZE = 10_000


def remove_static_cohort_members(team_id: int, cohort_id: int, person_ids: Sequence[int]) -> None:
    """Remove people from a static cohort, from ClickHouse first and then Postgres.

    Postgres keeps them until ClickHouse no longer does, so a retry after a failure finds them again.
    """
    from posthog.personhog_client.client import get_personhog_client, personhog_call
    from posthog.personhog_client.proto import DeleteCohortMembersByPersonIdsRequest, GetPersonsRequest

    from products.cohorts.backend.models.cohort import Cohort

    if not person_ids or not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        return

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    def person_uuids() -> list[uuid.UUID]:
        uuids: list[uuid.UUID] = []
        for start in range(0, len(person_ids), _GET_PERSONS_MAX_IDS):
            ids = list(person_ids[start : start + _GET_PERSONS_MAX_IDS])
            response = client.get_persons(GetPersonsRequest(team_id=team_id, person_ids=ids))
            uuids.extend(uuid.UUID(person.uuid) for person in response.persons)
        return uuids

    uuids = personhog_call("get_persons", person_uuids)
    for start in range(0, len(uuids), _REMOVE_MEMBERS_CHUNK_SIZE):
        remove_people_from_static_cohort(
            uuids[start : start + _REMOVE_MEMBERS_CHUNK_SIZE], cohort_id, team_id=team_id, wait_for_local_replica=True
        )

    def delete_members() -> None:
        for start in range(0, len(person_ids), _REMOVE_MEMBERS_CHUNK_SIZE):
            ids = list(person_ids[start : start + _REMOVE_MEMBERS_CHUNK_SIZE])
            client.delete_cohort_members_by_person_ids(
                DeleteCohortMembersByPersonIdsRequest(cohort_id=cohort_id, person_ids=ids)
            )

    personhog_call("delete_cohort_members_by_person_ids", delete_members)


_DELETE_BULK_MAX_ITERATIONS = 10_000


def _delete_cohort_members_bulk_via_personhog(
    cohort_ids: list[int], batch_size: int, timeout: float | None = None
) -> int:
    from posthog.personhog_client.client import get_personhog_client
    from posthog.personhog_client.proto import DeleteCohortMembersBulkRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    total_deleted = 0
    for _ in range(_DELETE_BULK_MAX_ITERATIONS):
        resp = client.delete_cohort_members_bulk(
            DeleteCohortMembersBulkRequest(cohort_ids=cohort_ids, batch_size=batch_size),
            timeout=timeout,
        )
        total_deleted += resp.deleted_count
        if resp.deleted_count < batch_size:
            break
    else:
        logger.error(
            "delete_cohort_members_bulk_max_iterations",
            cohort_ids=cohort_ids,
            total_deleted=total_deleted,
            max_iterations=_DELETE_BULK_MAX_ITERATIONS,
        )
    return total_deleted


def delete_cohort_members_bulk(
    team_id: int, cohort_ids: list[int], batch_size: int = 10_000, timeout: float | None = None
) -> int:
    """Delete all cohort membership rows for the given cohort IDs via personhog.

    Returns the total number of deleted rows.
    """
    from posthog.personhog_client.client import personhog_call

    if not cohort_ids:
        return 0

    return personhog_call(
        "delete_cohort_members_bulk",
        lambda: _delete_cohort_members_bulk_via_personhog(cohort_ids, batch_size, timeout),
    )


# The replica's cap on person ids per DeleteCohortMembersByPersonIds request.
DELETE_COHORT_MEMBERS_BY_PERSON_IDS_MAX = 10_000


class CohortOwnershipMismatch(Exception):
    """The cohort doesn't belong to the team the caller named."""


def _delete_cohort_members_by_person_ids_via_personhog(cohort_id: int, person_ids: list[int]) -> int:
    from posthog.personhog_client.client import get_personhog_client
    from posthog.personhog_client.proto import DeleteCohortMembersByPersonIdsRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    resp = client.delete_cohort_members_by_person_ids(
        DeleteCohortMembersByPersonIdsRequest(cohort_id=cohort_id, person_ids=person_ids)
    )
    return resp.deleted_count


def delete_cohort_members_by_person_ids(team_id: int, cohort_id: int, person_ids: list[int]) -> int:
    """Remove the given persons from a static cohort's membership via personhog, in one call.

    The RPC can't scope by team, because cohortpeople has no team_id, so this checks ownership once
    and raises on a mismatch instead of returning quietly: a prune that silently deleted nothing would
    report success. Returns the number of rows deleted. That count is for telemetry only, because
    chunks commit separately and a retry counts only its own deletes.
    """
    from posthog.personhog_client.client import personhog_call

    from products.cohorts.backend.models.cohort import Cohort

    if not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        raise CohortOwnershipMismatch(f"Cohort {cohort_id} does not belong to team {team_id}")
    if not person_ids:
        return 0
    if len(person_ids) > DELETE_COHORT_MEMBERS_BY_PERSON_IDS_MAX:
        raise ValueError(
            f"At most {DELETE_COHORT_MEMBERS_BY_PERSON_IDS_MAX} person IDs per call, got {len(person_ids)}"
        )

    return personhog_call(
        "delete_cohort_members_by_person_ids",
        lambda: _delete_cohort_members_by_person_ids_via_personhog(cohort_id, person_ids),
    )


def _count_cohort_members_via_personhog(cohort_ids: list[int], consistency: ReadConsistency) -> int:
    from posthog.personhog_client import consistency_to_read_options
    from posthog.personhog_client.client import get_personhog_client
    from posthog.personhog_client.proto import CountCohortMembersRequest

    client = get_personhog_client()
    if client is None:
        raise RuntimeError("personhog client not configured")

    resp = client.count_cohort_members(
        CountCohortMembersRequest(
            cohort_ids=cohort_ids,
            read_options=consistency_to_read_options(consistency),
        )
    )
    return resp.count


def count_cohort_members(team_id: int, cohort_id: int, *, consistency: ReadConsistency = "eventual") -> int:
    """Return the number of persons in a static cohort.

    Routes through personhog.

    Use ``consistency="strong"`` when reading immediately after a write
    (e.g. after inserting or deleting cohort members) to avoid stale counts
    from personhog's eventual consistency.
    """
    from posthog.personhog_client.client import personhog_call

    from products.cohorts.backend.models.cohort import Cohort

    if not Cohort.objects.filter(id=cohort_id, team_id=team_id).exists():
        return 0

    return personhog_call(
        "count_cohort_members",
        lambda: _count_cohort_members_via_personhog([cohort_id], consistency),
    )
