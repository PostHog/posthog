"""
Exposures precomputation for one experiment query: whether the query can read
from experiment_exposures_preaggregated, and the lazy-computation build that fills it.

The gates that every experiment query shares live in precompute_policy; this module
composes them with the build limits and runs the build.
"""

from datetime import datetime
from functools import cached_property
from typing import Any, Optional

from rest_framework.exceptions import ValidationError

from posthog.schema import ExperimentDataWarehouseNode, ExperimentFunnelMetric, ExperimentMeanMetric, PrecomputationMode

from posthog.dataclasses import frozen
from posthog.models.team.team import Team
from posthog.utils import ensure_utc

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
    LazyComputationResult,
    LazyComputationTable,
    ensure_precomputed,
)
from products.experiments.backend.facade.enums import PrecomputeSkipReason
from products.experiments.backend.hogql_queries.experiment_query_builder import ExperimentQueryBuilder
from products.experiments.backend.hogql_queries.exposure_query_logic import PERSON_ENTITY_KEY
from products.experiments.backend.hogql_queries.precompute_policy import (
    BLOCKING_PRECOMPUTE_SKIP_REASONS,
    experiment_precompute_ttl_schedule,
    project_flag_enabled,
    team_precompute_skip_reason,
)
from products.experiments.backend.metric_resolution import ExperimentMetric, metric_source_nodes
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig

DATA_WAREHOUSE_EXPOSURES_FEATURE_FLAG = "experiments-data-warehouse-exposures-preaggregation"


def data_warehouse_joins_on_person_id(metric: ExperimentMetric) -> bool:
    """
    Whether a mean or funnel metric matches each of its data warehouse rows to exposures by `person_id`.

    The precomputed table stores no events-side join key. These metrics read the join key of each entity through
    ExposureQueryBuilder.exposure_identifier_expr, which supplies a person_id join key from the entity_id of a
    precomputed row. The key must be exactly `person_id`: `person.id` joins the persons table in some
    persons-on-events modes, so it can differ from the entity. A ratio metric adds its join keys itself, so it
    stays on the events scan.
    """
    if not isinstance(metric, ExperimentMeanMetric | ExperimentFunnelMetric):
        return False
    warehouse_nodes = [node for node in metric_source_nodes(metric) if isinstance(node, ExperimentDataWarehouseNode)]
    return bool(warehouse_nodes) and all(node.events_join_key == PERSON_ENTITY_KEY for node in warehouse_nodes)


@frozen(slots=False)  # the cached properties need an instance __dict__
class ExposuresPrecompute:
    """The exposures precompute decisions and builds for one experiment query."""

    team: Team
    team_experiments_config: TeamExperimentsConfig
    experiment: Experiment
    window_start: Optional[datetime]
    window_end: datetime
    exposure_criteria: Any
    cohort_filter_sources: tuple[Any, ...]
    precomputation_mode: Optional[PrecomputationMode]
    is_data_warehouse_query: bool
    group_type_index: Optional[int]
    # A rule-linked experiment always scans events. The precomputed tables hold exposures that were built from
    # the legacy predicate, and no build or cache key tells the two predicates apart yet.
    is_rule_linked: bool = False
    # See data_warehouse_joins_on_person_id. A group-aggregated experiment has no person entity, and the group
    # gate refuses it.
    data_warehouse_joins_on_person_id: bool = False

    def ensure_precomputed(self, builder: ExperimentQueryBuilder) -> LazyComputationResult:
        if not self.window_start:
            raise ValidationError("Experiment must have a start date for lazy computation")

        query_string, placeholders = builder.get_exposure_query_for_precomputation()
        return ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=self.window_start,
            time_range_end=self.window_end,
            ttl_seconds=experiment_precompute_ttl_schedule(self.team.timezone),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
            sentinel_placeholders={"experiment_date_to"},
            end_is_data_horizon=True,
            # High-volume teams' builds OOM even at capped window widths; spilling the
            # GROUP BY to disk degrades gracefully instead of failing the build.
            spill_to_disk=True,
        )

    def data_until(self, result: LazyComputationResult) -> datetime:
        """The end of the exposures that `result` serves. A window that was built before its end, such as today's,
        holds the exposures up to the time of its build."""
        window_end = ensure_utc(self.window_end)
        return min(
            (
                window.computed_at
                for window in result.served_windows
                if window.computed_at is not None and window.computed_at < min(window.end, window_end)
            ),
            default=window_end,
        )

    @property
    def applicable(self) -> bool:
        # The PRECOMPUTED mode skips the policy gates, but no mode makes these builds work.
        # A group-aggregated build INSERT references $group_N, which the INSERT ... SELECT
        # analysis path can't resolve (MATERIALIZED on sharded_events), so every build fails
        # with UNKNOWN_IDENTIFIER. The data warehouse check also holds the kill switch, so no
        # mode turns that path on for a team with the flag off.
        if self.group_type_index is not None or self.is_rule_linked:
            return False
        if self.is_data_warehouse_query and not self._data_warehouse_reads_precomputed:
            return False
        return self.ineligibility_reason() not in BLOCKING_PRECOMPUTE_SKIP_REASONS

    @cached_property
    def _data_warehouse_reads_precomputed(self) -> bool:
        """
        Whether a data warehouse metric can read precomputed exposures: it joins on person_id, which each
        precomputed row holds as its entity, and the team has the flag on.
        """
        return self.data_warehouse_joins_on_person_id and self.data_warehouse_flag_enabled()

    def data_warehouse_flag_enabled(self) -> bool:
        """
        Kill switch for data warehouse metrics on precomputed exposures. Default-off and fail-safe: an absent or
        unevaluable flag keeps every data warehouse metric on the events scan.
        """
        return project_flag_enabled(self.team, DATA_WAREHOUSE_EXPOSURES_FEATURE_FLAG)

    def ineligibility_reason(self) -> Optional[PrecomputeSkipReason]:
        """Why precompute was not used, for the query-performance UI. None when it was attempted."""
        return self._ineligibility_reason

    @cached_property
    def _ineligibility_reason(self) -> Optional[PrecomputeSkipReason]:
        # The team gates can run a cohort query, and both the build decision and the query tag read this reason.
        if self.precomputation_mode == PrecomputationMode.PRECOMPUTED:
            return None
        if self.precomputation_mode == PrecomputationMode.DIRECT:
            return PrecomputeSkipReason.OVERRIDE_DIRECT

        blocked = team_precompute_skip_reason(
            self.team,
            self.team_experiments_config,
            self.experiment,
            self.exposure_criteria,
            *self.cohort_filter_sources,
        )
        if blocked is not None:
            return blocked

        if self.is_data_warehouse_query and not self._data_warehouse_reads_precomputed:
            return PrecomputeSkipReason.DATA_WAREHOUSE
        if self.group_type_index is not None:
            return PrecomputeSkipReason.GROUP_AGGREGATION
        if self.is_rule_linked:
            return PrecomputeSkipReason.FLAG_RULE
        return None  # precompute was attempted; a direct path means the build failed / wasn't ready
