"""
Metric-events precomputation for one events/actions metric source.

A mean metric has one source, a ratio metric has two (numerator and denominator),
and all of them aggregate the same (entity_id, timestamp, value) rows at read time.
The build query and the precomputed read below are therefore written per source, so
a ratio side with the same source and conversion window as a mean metric produces the
same build query, hashes the same, and shares its precompute jobs.
"""

from posthog.schema import ActionsNode, EventsNode, ExperimentMetricMathType

from posthog.hogql import ast
from posthog.hogql.constants import HogQLQuerySettings
from posthog.hogql.parser import parse_expr
from posthog.hogql.visitor import TraversingVisitor

from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models.team.team import Team

from products.experiments.backend.hogql_queries.base_query_utils import event_or_action_to_filter
from products.experiments.backend.hogql_queries.experiment_cuped_query_builder import extend_date_from_for_cuped
from products.experiments.backend.hogql_queries.experiment_metric_values import build_value_expr

METRIC_EVENTS_TABLE = "experiment_metric_events_preaggregated"


def build_metric_events_precompute_query(
    *,
    team: Team,
    source: EventsNode | ActionsNode,
    entity_key: str,
    date_range_query: QueryDateRange,
    conversion_window_seconds: int,
    distinct_id_column_sql: str,
    cuped_lookback_days: int | None = None,
) -> tuple[str, dict[str, ast.Expr]]:
    """
    Returns the SELECT query that the lazy computation system wraps in an
    INSERT INTO experiment_metric_events_preaggregated. This is the write
    path. It scans the events table and stores one row per matching metric
    event with its per-event value in numeric_value. For numeric math the
    value is already coalesced to a non-null float by build_value_expr(),
    so storing it in the non-nullable numeric_value column is lossless.
    For ID-valued math (dau, unique_session) the read side counts distinct
    IDs from entity_id/session_id instead, and numeric_value stores the
    same constant a count metric stores, so the build query hashes the same
    as a count metric on the same source and the two share precompute jobs.

    The query uses {time_window_min} and {time_window_max} placeholders filled
    by the lazy computation system for each daily bucket. The experiment date
    bounds must stay named placeholders (the caller declares experiment_date_to
    a sentinel) rather than reusing build_metric_predicate(), which bakes the
    resolved dates into the AST. The window end of a running experiment moves,
    so baked dates would change the job hash and defeat cache reuse.

    distinct_id_column_sql comes from
    ExperimentQueryContext.precompute_distinct_id_column_sql(). It is empty, or
    it is the column that stores the distinct_id of the event.

    With cuped_lookback_days the scan starts that many days before the experiment,
    so the stored rows also cover the CUPED pre-exposure window. The rolled-back
    date is part of the job hash, so a CUPED metric builds its own jobs and a
    metric without CUPED keeps the jobs it has.
    """
    # The job hash includes the parser source position of each node, so a change to
    # this template's whitespace invalidates every cached job. Keep it byte for byte.
    query_string = (
        """
            SELECT
                {entity_key} AS entity_id,
                timestamp AS timestamp,
                uuid AS event_uuid,
                `$session_id` AS session_id,
                {value_expr} AS numeric_value"""
        + distinct_id_column_sql
        + """
            FROM events
            WHERE timestamp >= {time_window_min}
                AND timestamp < {time_window_max}
                AND timestamp >= {experiment_date_from}
                AND timestamp < {experiment_date_to} + toIntervalSecond({conversion_window_seconds})
                AND {metric_event_filter}
        """
    )

    math_type = getattr(source, "math", None) or ExperimentMetricMathType.TOTAL
    if math_type in (ExperimentMetricMathType.DAU, ExperimentMetricMathType.UNIQUE_SESSION):
        # build_value_expr() returns the ID itself for these math types, which
        # cannot go into the Float64 column. Build the count-metric expression
        # node for node so repr-based job hashing matches a count metric build.
        value_expr: ast.Expr = ast.Call(
            name="coalesce",
            args=[ast.Call(name="toFloat", args=[ast.Constant(value=1)]), ast.Constant(value=0)],
        )
    else:
        value_expr = build_value_expr(source)

    placeholders: dict[str, ast.Expr] = {
        "entity_key": parse_expr(entity_key),
        "value_expr": value_expr,
        "experiment_date_from": extend_date_from_for_cuped(date_range_query.date_from_as_hogql(), cuped_lookback_days),
        "experiment_date_to": date_range_query.date_to_as_hogql(),
        "conversion_window_seconds": ast.Constant(value=conversion_window_seconds),
        "metric_event_filter": event_or_action_to_filter(team, source),
    }

    return query_string, placeholders


def build_precomputed_metric_events_cte(
    *,
    cte_name: str,
    source: EventsNode | ActionsNode,
    entity_id_sql: str,
    job_ids_placeholder: str,
    aggregate_in_order: bool,
) -> str:
    """
    A CTE that reads one source's metric events from the precomputed table instead
    of scanning events, with the same (entity_id, timestamp, value) columns as the
    direct-scan CTE it replaces. Uses the placeholders from
    build_precomputed_metric_events_placeholders() plus {job_ids_placeholder}.

    With aggregate_in_order the dedup groups by the sort columns of the table, for
    the setting that aggregate_metric_events_dedup_in_order puts on the query.
    entity_id_sql must then be a function of entity_id; the query context decides.

    cte_name and job_ids_placeholder are internal identifiers, never user input, so
    interpolating them into the query string is safe.
    """
    # Filter by experiment date range: jobs can cover broader time ranges than
    # the experiment for cache reuse, so the read must filter. The upper
    # bound includes the conversion window since metric events can occur after
    # experiment end, mirroring build_metric_predicate() on the direct path.
    # GROUP BY collapses replayed rows by event identity: ReplacingMergeTree only
    # dedups at merge time and this read doesn't use FINAL, so a re-applied build
    # INSERT would otherwise double-count sums. Same defense as the exposures read;
    # the funnel read skips it because funnel evaluation tolerates duplicate events.
    # With aggregate_in_order the key is the sort columns of the table after team_id, which
    # the WHERE fixes, so ClickHouse finishes each group as the sorted rows stream past
    # instead of holding every event of the metric in a hash table. For a metric whose
    # table is as big as the raw events, that hash table cost more memory and time than
    # the raw scan it replaced. The job id leads the sort order, so it joins the key; the
    # executor never serves two jobs that overlap in time, so a replayed row still meets
    # its original under one job id.
    # For ID-valued math the value is the ID itself: the entity
    # is the person (dau) and session_id is the unique_session value,
    # so the downstream count(distinct) matches the direct path.
    math_type = getattr(source, "math", None) or ExperimentMetricMathType.TOTAL
    if math_type == ExperimentMetricMathType.DAU:
        value_select = entity_id_sql
    elif math_type == ExperimentMetricMathType.UNIQUE_SESSION:
        value_select = "any(t.session_id)"
    else:
        value_select = "any(t.numeric_value)"
    if aggregate_in_order:
        group_by = "t.job_id, t.entity_id, t.timestamp, t.event_uuid"
    else:
        group_by = f"{entity_id_sql}, t.timestamp, t.event_uuid"
    return f"""
        {cte_name} AS (
            SELECT
                {entity_id_sql} AS entity_id,
                t.timestamp AS timestamp,
                {value_select} AS value
            FROM {METRIC_EVENTS_TABLE} AS t
            WHERE t.job_id IN {{{job_ids_placeholder}}}
                AND t.team_id = {{metric_events_team_id}}
                AND t.timestamp >= {{metric_events_date_from}}
                AND t.timestamp < {{metric_events_date_to}} + toIntervalSecond({{metric_events_conversion_window_seconds}})
            GROUP BY {group_by}
        )"""


def build_precomputed_metric_events_placeholders(
    *,
    team: Team,
    date_range_query: QueryDateRange,
    conversion_window_seconds: int,
    cuped_lookback_days: int | None = None,
) -> dict[str, ast.Expr]:
    """
    The placeholders every build_precomputed_metric_events_cte() CTE of one query shares.
    With cuped_lookback_days the read starts that many days before the experiment, matching
    the build, so the CUPED pre-exposure window comes from the precomputed rows.
    """
    return {
        "metric_events_team_id": ast.Constant(value=team.id),
        "metric_events_date_from": extend_date_from_for_cuped(
            date_range_query.date_from_as_hogql(), cuped_lookback_days
        ),
        "metric_events_date_to": date_range_query.date_to_as_hogql(),
        "metric_events_conversion_window_seconds": ast.Constant(value=conversion_window_seconds),
    }


def spread_metric_events_reads_across_replicas(query: ast.SelectQuery) -> ast.SelectQuery:
    """
    Lets metric-events reads use either aux replica, because their builds insert with quorum on both;
    the outer query keeps the exposures in_order. ClickHouse does not document per-subquery
    load_balancing (ClickHouse#63078), so a printer test guards it.
    """
    _MetricEventsReadBalancer().visit(query)
    return query


class _MetricEventsReadBalancer(TraversingVisitor):
    def visit_select_query(self, node: ast.SelectQuery) -> None:
        if _reads_metric_events_table(node):
            node.settings = HogQLQuerySettings(load_balancing="random")
        super().visit_select_query(node)


def aggregate_metric_events_dedup_in_order(query: ast.SelectQuery) -> ast.SelectQuery:
    """
    Sets optimize_aggregation_in_order on the top-level query when a metric-events read in it
    groups rows, so the dedup that build_precomputed_metric_events_cte keyed on the sort columns
    runs in order. The setting has to sit on the top-level query: on the subquery itself ClickHouse
    reads the table in order but still aggregates through a hash table. It reaches every GROUP BY
    in the query, where it only takes effect on a key that follows the sort order of its table.
    """
    finder = _MetricEventsGroupByFinder()
    finder.visit(query)
    if not finder.found:
        return query
    settings = query.settings or HogQLQuerySettings()
    settings.optimize_aggregation_in_order = True
    query.settings = settings
    return query


class _MetricEventsGroupByFinder(TraversingVisitor):
    def __init__(self) -> None:
        super().__init__()
        self.found = False

    def visit_select_query(self, node: ast.SelectQuery) -> None:
        if _reads_metric_events_table(node) and node.group_by:
            self.found = True
        super().visit_select_query(node)


def _reads_metric_events_table(node: ast.SelectQuery) -> bool:
    join = node.select_from
    return join is not None and isinstance(join.table, ast.Field) and join.table.chain == [METRIC_EVENTS_TABLE]
