from typing import TYPE_CHECKING, cast

from posthog.schema import ActionsNode, EventsNode, ExperimentDataWarehouseNode, ExperimentMeanMetric

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select

from products.experiments.backend.hogql_queries.base_query_utils import (
    WINSORIZATION_BOUNDS_WINDOW,
    is_session_property_metric,
    validate_session_property,
    winsorization_bound_expr,
)
from products.experiments.backend.hogql_queries.experiment_exposure_query_builder import ExposureQueryBuilder
from products.experiments.backend.hogql_queries.metric_source import MetricSourceInfo
from products.experiments.backend.hogql_queries.metric_source_precompute import (
    build_metric_events_precompute_query,
    build_precomputed_metric_events_cte,
    build_precomputed_metric_events_placeholders,
)

if TYPE_CHECKING:
    from products.experiments.backend.hogql_queries.experiment_query_builder import ExperimentQueryBuilder


class MeanQueryBuilder:
    """
    Builds mean-metric queries (count, sum, avg, etc.), including the
    winsorized and session-property variants.

    The class holds a reference to the owning ``ExperimentQueryBuilder`` and
    reads shared state (metric, entity key, CUPED config, breakdown injector)
    and the shared exposure, metric-value, and CUPED helpers through it.
    """

    def __init__(
        self,
        builder: "ExperimentQueryBuilder",
        exposure: ExposureQueryBuilder,
        *,
        metric_events_job_ids: list[str] | None = None,
    ):
        self._b = builder
        self._exposure = exposure
        self._metric_events_job_ids = metric_events_job_ids

    def get_session_property_ctes(self) -> str:
        """
        A session property has one value per session, not per event. Without
        deduplication, every event in a session adds the full session value, so
        the result scales with the event count. Each session must contribute once.

        Pattern:
        1. metric_events_by_session: GROUP BY $session_id, get any(session.$property)
        2. metric_events: Join with exposures, filter by temporal ordering
        3. entity_metrics: Aggregate across sessions per entity
        """
        assert isinstance(self._b.metric, ExperimentMeanMetric)
        assert isinstance(self._b.metric.source, (ActionsNode, EventsNode))

        session_property = validate_session_property(self._b.metric.source)

        return f"""
            exposures AS (
                {{exposure_select_query}}
            ),

            metric_events_by_session AS (
                SELECT
                    {{entity_key}} AS entity_id,
                    `$session_id` AS session_id,
                    any(session.`{session_property}`) AS session_value,
                    min(timestamp) AS first_event_timestamp
                FROM events
                WHERE {{metric_predicate}}
                    AND `$session_id` IS NOT NULL
                    AND `$session_id` != ''
                GROUP BY {{entity_key}}, `$session_id`
            ),

            metric_events AS (
                SELECT
                    exposures.entity_id AS entity_id,
                    exposures.variant AS variant,
                    toFloat(coalesce(metric_events_by_session.session_value, 0)) AS value,
                    metric_events_by_session.session_id AS session_id
                FROM exposures
                INNER JOIN metric_events_by_session
                    ON exposures.entity_id = metric_events_by_session.entity_id
                    AND metric_events_by_session.first_event_timestamp >= exposures.first_exposure_time
                    AND {{session_conversion_window_predicate}}
            ),

            entity_metrics AS (
                SELECT
                    entity_id,
                    variant,
                    {{value_agg}} AS value
                FROM metric_events
                GROUP BY entity_id, variant
            )
        """

    def get_mean_query_common_ctes(self) -> str:
        """
        Returns the common CTEs used by both regular and winsorized mean queries.
        Supports both regular events and data warehouse sources.
        """
        assert isinstance(self._b.metric, ExperimentMeanMetric)

        if isinstance(self._b.metric.source, (ActionsNode, EventsNode)) and is_session_property_metric(
            self._b.metric.source
        ):
            return self.get_session_property_ctes()

        source_info = MetricSourceInfo.from_source(self._b.metric.source, entity_key=self._b.entity_key)

        if source_info.kind == "datawarehouse":
            join_condition = "{join_condition}"
        else:
            join_condition = "exposures.entity_id = metric_events.entity_id"

        if self._b.cuped_config.enabled:
            join_window_predicate = "({conversion_window_predicate} OR {cuped_pre_window_predicate})"
            entity_metric_selects = """
                    {value_agg} AS value,
                    {covariate_value_agg} AS covariate_value"""
        else:
            join_window_predicate = "{conversion_window_predicate}"
            entity_metric_selects = """
                    {value_agg} AS value"""

        if self._metric_events_job_ids:
            # Read from the precomputed table instead of scanning events. Only reachable for
            # eligible metrics (no breakdowns/DW/session properties). With CUPED the join
            # predicate above also admits the pre-exposure window, which the precomputed rows
            # cover because the build and the read start lookback_days before the experiment.
            assert isinstance(self._b.metric.source, (ActionsNode, EventsNode))
            metric_events_cte = build_precomputed_metric_events_cte(
                cte_name="metric_events",
                source=self._b.metric.source,
                entity_id_sql=self._b.context.precomputed_entity_id_sql(),
                job_ids_placeholder="metric_events_job_ids",
                aggregate_in_order=self._b.context.precomputed_metric_events_aggregate_in_order(),
            )
        else:
            metric_events_cte = """
            metric_events AS (
                SELECT
                    {entity_key} AS entity_id,
                    {metric_timestamp_field} AS timestamp,
                    {value_expr} AS value
                    -- breakdown columns added programmatically below
                FROM {metric_table}
                WHERE {metric_predicate}
            )"""

        return f"""
            exposures AS (
                {{exposure_select_query}}
            ),

            {metric_events_cte},

            entity_metrics AS (
                SELECT
                    exposures.entity_id AS entity_id,
                    exposures.variant AS variant,
{entity_metric_selects}
                    -- breakdown columns added programmatically below
                FROM exposures
                LEFT JOIN metric_events ON {join_condition}
                    AND {join_window_predicate}
                GROUP BY exposures.entity_id, exposures.variant
                -- breakdown columns added programmatically below
            )
        """

    def get_mean_query_common_placeholders(self) -> dict:
        """
        Returns the common placeholders used by both regular and winsorized mean queries.
        Supports both regular events and data warehouse sources.
        """
        assert isinstance(self._b.metric, ExperimentMeanMetric)

        is_session_property = isinstance(
            self._b.metric.source, (ActionsNode, EventsNode)
        ) and is_session_property_metric(self._b.metric.source)

        if is_session_property:
            return self.get_session_property_placeholders()

        source_info = MetricSourceInfo.from_source(self._b.metric.source, entity_key=self._b.entity_key)

        exposure_query = self._exposure.select_query()
        if source_info.kind == "datawarehouse":
            assert isinstance(self._b.metric.source, ExperimentDataWarehouseNode)
            events_join_key_parts = cast(list[str | int], self._b.metric.source.events_join_key.split("."))

            # argMin takes the join key from the first exposure, so each entity_id gets one
            # exposure_identifier. Do not add the join key to GROUP BY: a user with exposures
            # that carry different join key values would then fan out into several rows.
            exposure_query.select.append(
                ast.Alias(
                    alias="exposure_identifier",
                    expr=ast.Call(
                        name="argMin",
                        args=[ast.Field(chain=events_join_key_parts), ast.Field(chain=["timestamp"])],
                    ),
                )
            )

        metric_predicate = self._b._build_metric_predicate(
            table_alias=source_info.table_name,
            cuped_lookback_days=self._cuped_lookback_days(),
        )
        conversion_window_predicate = self._b._build_conversion_window_predicate()

        placeholders: dict = {
            "exposure_select_query": exposure_query,
            "entity_key": source_info.entity_key,
            "metric_timestamp_field": ast.Field(chain=[source_info.timestamp_field]),
            "metric_table": ast.Field(chain=[source_info.table_name]),
            "metric_predicate": metric_predicate,
            "value_expr": self._b._build_value_expr(),
            "value_agg": self._b._build_value_aggregation_expr(
                value_expr=self._b._build_windowed_metric_value_expr(conversion_window_predicate)
                if self._b.cuped_config.enabled
                else None
            ),
            "conversion_window_predicate": conversion_window_predicate,
        }

        if self._b.cuped_config.enabled:
            cuped_pre_window_predicate = self._b._build_cuped_pre_window_predicate()
            placeholders["cuped_pre_window_predicate"] = cuped_pre_window_predicate
            placeholders["covariate_value_agg"] = self._b._build_value_aggregation_expr(
                value_expr=self._b._build_windowed_metric_value_expr(cuped_pre_window_predicate)
            )

        if self._metric_events_job_ids:
            placeholders["metric_events_job_ids"] = ast.Constant(value=self._metric_events_job_ids)
            placeholders.update(
                build_precomputed_metric_events_placeholders(
                    team=self._b.team,
                    date_range_query=self._b.date_range_query,
                    conversion_window_seconds=self._b._get_conversion_window_seconds(),
                    cuped_lookback_days=self._cuped_lookback_days(),
                )
            )

        if source_info.kind == "datawarehouse":
            placeholders["join_condition"] = parse_expr(
                "toString(exposures.exposure_identifier) = toString(metric_events.entity_id)"
            )

        return placeholders

    def get_session_property_placeholders(self) -> dict:
        """Placeholders for the CTEs from get_session_property_ctes()."""
        assert isinstance(self._b.metric, ExperimentMeanMetric)

        exposure_query = self._exposure.select_query()

        return {
            "exposure_select_query": exposure_query,
            "entity_key": parse_expr(self._b.entity_key),
            "metric_predicate": self._b._build_metric_predicate(table_alias="events"),
            "value_agg": self._b._build_value_aggregation_expr(),
            "session_conversion_window_predicate": self._b._build_session_conversion_window_predicate(),
        }

    def get_mean_metric_events_query_for_precomputation(self) -> tuple[str, dict[str, ast.Expr]]:
        """The write-path SELECT for this metric's source; see build_metric_events_precompute_query()."""
        assert isinstance(self._b.metric, ExperimentMeanMetric)
        source = self._b.metric.source
        assert isinstance(source, (ActionsNode, EventsNode))

        return build_metric_events_precompute_query(
            team=self._b.team,
            source=source,
            entity_key=self._b.entity_key,
            date_range_query=self._b.date_range_query,
            conversion_window_seconds=self._b._get_conversion_window_seconds(),
            distinct_id_column_sql=self._b.context.precompute_distinct_id_column_sql("distinct_id"),
            cuped_lookback_days=self._cuped_lookback_days(),
        )

    def _cuped_lookback_days(self) -> int | None:
        """The CUPED lookback the metric-events scan rolls back by, or None without CUPED."""
        return self._b.cuped_config.lookback_days if self._b.cuped_config.enabled else None

    def build_mean_query(self) -> ast.SelectQuery:
        assert isinstance(self._b.metric, ExperimentMeanMetric)

        needs_winsorization = (
            self._b.metric.lower_bound_percentile is not None or self._b.metric.upper_bound_percentile is not None
        )

        if needs_winsorization:
            return self.build_mean_query_with_winsorization()

        common_ctes = self.get_mean_query_common_ctes()
        cuped_selects = (
            """,
                sum(entity_metrics.covariate_value) AS covariate_sum,
                sum(power(entity_metrics.covariate_value, 2)) AS covariate_sum_squares,
                sum(entity_metrics.value * entity_metrics.covariate_value) AS covariate_sum_product"""
            if self._b.cuped_config.enabled
            else ""
        )

        # When a threshold is set, each user's value collapses to a binary "reached the
        # threshold" outcome, turning the mean into a proportion. total_sum becomes the
        # count of users who crossed; sum_of_squares equals it since 1^2 = 1 and 0^2 = 0.
        if self._b.metric.threshold is not None:
            per_user_value = "if(entity_metrics.value >= {threshold}, 1, 0)"
            total_sum_expr = f"sum({per_user_value})"
            total_sum_squares_expr = total_sum_expr
        else:
            total_sum_expr = "sum(entity_metrics.value)"
            total_sum_squares_expr = "sum(power(entity_metrics.value, 2))"

        placeholders = self.get_mean_query_common_placeholders()
        if self._b.metric.threshold is not None:
            placeholders["threshold"] = ast.Constant(value=self._b.metric.threshold)

        query = parse_select(
            f"""
            WITH {common_ctes}

            SELECT
                entity_metrics.variant AS variant,
                count(entity_metrics.entity_id) AS num_users,
                {total_sum_expr} AS total_sum,
                {total_sum_squares_expr} AS total_sum_of_squares{cuped_selects}
                -- breakdown columns added programmatically below
            FROM entity_metrics
            GROUP BY entity_metrics.variant
            -- breakdown columns added programmatically below
            """,
            placeholders=placeholders,
        )

        assert isinstance(query, ast.SelectQuery)

        if self._b.breakdown_injector:
            self._b.breakdown_injector.inject_mean_breakdown_columns(query, final_cte_name="entity_metrics")

        return query

    def build_mean_query_with_winsorization(self) -> ast.SelectQuery:
        """
        Clamps each entity's value to percentile-based bounds to limit the
        effect of outliers.

        The bounds are window aggregates over entity_metrics. ClickHouse inlines
        a CTE at each reference, so a separate bounds CTE that reads
        entity_metrics would scan the exposures and the metric events twice.
        """
        assert isinstance(self._b.metric, ExperimentMeanMetric)

        if self._b.metric.lower_bound_percentile is not None:
            lower_bound_expr = winsorization_bound_expr(
                self._b.metric.lower_bound_percentile, "entity_metrics.value", window=WINSORIZATION_BOUNDS_WINDOW
            )
        else:
            lower_bound_expr = ast.WindowFunction(
                name="min",
                exprs=[ast.Field(chain=["entity_metrics", "value"])],
                over_identifier=WINSORIZATION_BOUNDS_WINDOW,
            )

        if self._b.metric.upper_bound_percentile is not None:
            upper_bound_expr = winsorization_bound_expr(
                self._b.metric.upper_bound_percentile,
                "entity_metrics.value",
                ignore_zeros=bool(getattr(self._b.metric, "ignore_zeros", False)),
                window=WINSORIZATION_BOUNDS_WINDOW,
            )
        else:
            upper_bound_expr = ast.WindowFunction(
                name="max",
                exprs=[ast.Field(chain=["entity_metrics", "value"])],
                over_identifier=WINSORIZATION_BOUNDS_WINDOW,
            )

        common_ctes = self.get_mean_query_common_ctes()
        placeholders = self.get_mean_query_common_placeholders()
        winsorized_cuped_select = (
            """,
                    entity_metrics.covariate_value AS covariate_value"""
            if self._b.cuped_config.enabled
            else ""
        )
        cuped_selects = (
            """,
                sum(winsorized_entity_metrics.covariate_value) AS covariate_sum,
                sum(power(winsorized_entity_metrics.covariate_value, 2)) AS covariate_sum_squares,
                sum(winsorized_entity_metrics.value * winsorized_entity_metrics.covariate_value) AS covariate_sum_product"""
            if self._b.cuped_config.enabled
            else ""
        )

        placeholders["lower_bound"] = lower_bound_expr
        placeholders["upper_bound"] = upper_bound_expr

        query = parse_select(
            f"""
            WITH {common_ctes},

            winsorized_entity_metrics AS (
                SELECT
                    entity_metrics.entity_id AS entity_id,
                    entity_metrics.variant AS variant,
                    least(greatest({{lower_bound}}, entity_metrics.value), {{upper_bound}}) AS value{winsorized_cuped_select}
                    -- breakdown columns added programmatically below
                FROM entity_metrics
                WINDOW {WINSORIZATION_BOUNDS_WINDOW} AS ()
                -- PARTITION BY breakdown columns added programmatically below
            )

            SELECT
                winsorized_entity_metrics.variant AS variant,
                count(winsorized_entity_metrics.entity_id) AS num_users,
                sum(winsorized_entity_metrics.value) AS total_sum,
                sum(power(winsorized_entity_metrics.value, 2)) AS total_sum_of_squares{cuped_selects}
                -- breakdown columns added programmatically below
            FROM winsorized_entity_metrics
            GROUP BY winsorized_entity_metrics.variant
            -- breakdown columns added programmatically below
            """,
            placeholders=placeholders,
        )

        assert isinstance(query, ast.SelectQuery)

        if self._b.breakdown_injector:
            self._b.breakdown_injector.inject_mean_breakdown_columns(query, final_cte_name="winsorized_entity_metrics")

        return query
