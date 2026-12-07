from datetime import UTC, datetime, timedelta

import time_machine
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    EventsNode,
    ExperimentDataWarehouseNode,
    ExperimentFunnelMetric,
    ExperimentMeanMetric,
    ExperimentQuery,
    ExperimentRatioMetric,
    PrecomputationMode,
)

from posthog.clickhouse.preaggregation.experiment_exposures_sql import SHARDED_EXPERIMENT_EXPOSURES_TABLE
from posthog.clickhouse.preaggregation.experiment_metric_events_sql import SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE
from posthog.models.deletion_targets import EVENTS, DeletionTarget
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team import Team

from products.cohorts.backend.models.cohort import Cohort
from products.experiments.backend.facade.enums import PrecomputeSkipReason
from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner
from products.experiments.backend.hogql_queries.exposures_precompute import (
    ExposuresPrecompute,
    data_warehouse_joins_on_person_id,
)
from products.experiments.backend.hogql_queries.precompute_policy import (
    MIN_PRECOMPUTATION_DURATION_SECONDS,
    experiment_has_min_runtime_for_precomputation,
    has_uncalculated_cohorts,
    precompute_person_resolution_enabled,
)
from products.experiments.backend.hogql_queries.test.experiment_query_runner.base import ExperimentQueryRunnerBaseTest
from products.experiments.backend.metric_resolution import ExperimentMetric
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig

_POLICY_MODULE = "products.experiments.backend.hogql_queries.precompute_policy"


class TestPrecomputationDurationGate:
    @parameterized.expand(
        [
            # name, start_offset_seconds, end_offset_seconds (None = no end_date), expected
            ("no_start_date", None, None, False),
            ("draft_no_start", None, 7 * 24 * 3600, False),
            ("just_started_no_end", -60, None, False),
            ("six_hours_old_running", -6 * 3600, 7 * 24 * 3600, False),
            ("just_under_threshold_running", -(MIN_PRECOMPUTATION_DURATION_SECONDS - 60), None, False),
            ("at_threshold_running", -MIN_PRECOMPUTATION_DURATION_SECONDS, None, True),
            ("one_day_old_running", -24 * 3600, 7 * 24 * 3600, True),
            ("future_end_date_short_runtime", -3600, 30 * 24 * 3600, False),
            ("completed_short_in_past", -(8 * 24 * 3600), -(7 * 24 * 3600 + 23 * 3600), False),
            ("completed_long_in_past", -(8 * 24 * 3600), -(7 * 24 * 3600), True),
        ]
    )
    def test_gate(self, _name, start_offset_seconds, end_offset_seconds, expected):
        now = datetime(2026, 4, 30, 12, 0, 0, tzinfo=UTC)
        start_date = None if start_offset_seconds is None else now + timedelta(seconds=start_offset_seconds)
        end_date = None if end_offset_seconds is None else now + timedelta(seconds=end_offset_seconds)

        with time_machine.travel(now, tick=False):
            assert experiment_has_min_runtime_for_precomputation(start_date, end_date) is expected


class TestPersonResolutionGate:
    @parameterized.expand(
        [
            # name, flag_on, swept_tables, expected
            (
                "flag_on_both_tables_swept",
                True,
                (SHARDED_EXPERIMENT_EXPOSURES_TABLE(), SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE()),
                True,
            ),
            ("flag_on_one_table_swept", True, (SHARDED_EXPERIMENT_EXPOSURES_TABLE(),), False),
            ("flag_on_no_table_swept", True, (), False),
            (
                "flag_off_both_tables_swept",
                False,
                (SHARDED_EXPERIMENT_EXPOSURES_TABLE(), SHARDED_EXPERIMENT_METRIC_EVENTS_TABLE()),
                False,
            ),
        ]
    )
    def test_gate(self, _name, flag_on, swept_tables, expected):
        deletion_targets = (EVENTS, *(DeletionTarget(data_table=table, read_table=table) for table in swept_tables))

        with (
            patch(f"{_POLICY_MODULE}.DEFAULT_DELETION_TARGETS", deletion_targets),
            patch(f"{_POLICY_MODULE}.posthoganalytics.feature_enabled", return_value=flag_on),
        ):
            assert precompute_person_resolution_enabled(Team(id=1)) is expected


def _warehouse_node(events_join_key: str) -> ExperimentDataWarehouseNode:
    return ExperimentDataWarehouseNode(
        table_name="usage",
        events_join_key=events_join_key,
        data_warehouse_join_key="posthog_person_id",
        timestamp_field="ds",
    )


class TestDataWarehouseJoinsOnPersonId:
    @parameterized.expand(
        [
            ("mean_on_person_id", ExperimentMeanMetric(source=_warehouse_node("person_id")), True),
            # Through the persons table in some persons-on-events modes, so it can differ from the entity.
            ("mean_on_person_dot_id", ExperimentMeanMetric(source=_warehouse_node("person.id")), False),
            ("mean_on_distinct_id", ExperimentMeanMetric(source=_warehouse_node("distinct_id")), False),
            (
                "funnel_on_person_id",
                ExperimentFunnelMetric(series=[EventsNode(event="purchase"), _warehouse_node("person_id")]),
                True,
            ),
            (
                "funnel_on_a_property",
                ExperimentFunnelMetric(series=[EventsNode(event="purchase"), _warehouse_node("properties.$user_id")]),
                False,
            ),
            (
                "ratio_on_person_id",
                ExperimentRatioMetric(numerator=_warehouse_node("person_id"), denominator=_warehouse_node("person_id")),
                False,
            ),
            ("events_only", ExperimentMeanMetric(source=EventsNode(event="purchase")), False),
        ]
    )
    def test_metric(self, _name: str, metric: ExperimentMetric, expected: bool) -> None:
        assert data_warehouse_joins_on_person_id(metric) is expected


def _cohort_exposure_criteria(cohort_id: int) -> dict:
    return {
        "exposure_config": {
            "kind": "ExperimentEventExposureConfig",
            "event": "$feature_flag_called",
            "properties": [{"key": "id", "type": "cohort", "value": cohort_id, "operator": "in"}],
        }
    }


@override_settings(IN_UNIT_TESTING=True)
class TestUncalculatedCohortGate(ExperimentQueryRunnerBaseTest):
    @parameterized.expand(
        [
            # name, is_static, version, is_calculating, expected
            ("dynamic_never_calculated", False, None, True, True),
            ("dynamic_calculated", False, 1, False, False),
            ("dynamic_mid_recalculation", False, 3, True, False),
            ("static_populating", True, None, True, True),
            ("static_populated", True, None, False, False),
        ]
    )
    def test_cohort_states(self, _name, is_static, version, is_calculating, expected):
        cohort = Cohort.objects.create(team=self.team, name="test cohort", is_static=is_static)
        Cohort.objects.filter(pk=cohort.pk).update(version=version, is_calculating=is_calculating)

        assert has_uncalculated_cohorts(self.team, _cohort_exposure_criteria(cohort.pk)) is expected

    def test_no_cohort_references_returns_false(self):
        criteria = {
            "exposure_config": {
                "kind": "ExperimentEventExposureConfig",
                "event": "$feature_flag_called",
                "properties": [{"key": "email", "type": "person", "value": "@x.com", "operator": "icontains"}],
            }
        }
        assert has_uncalculated_cohorts(self.team, criteria, None) is False

    def test_finds_cohort_in_pydantic_metric(self):
        cohort = Cohort.objects.create(team=self.team, name="test cohort")
        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", properties=[{"key": "id", "type": "cohort", "value": cohort.pk}])
        )
        assert has_uncalculated_cohorts(self.team, metric) is True

    @time_machine.travel("2026-04-30T12:00:00Z", tick=False)
    def test_exposures_precompute_waits_for_first_cohort_calculation(self):
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2026, 4, 29, 0, 0, 0),  # over the duration threshold
        )
        cohort = Cohort.objects.create(team=self.team, name="fresh cohort", is_calculating=True)
        experiment.exposure_criteria = _cohort_exposure_criteria(cohort.pk)
        experiment.save()
        self._enable_precomputation()

        metric = ExperimentMeanMetric(source=EventsNode(event="purchase"))
        query = ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric)

        runner = ExperimentQueryRunner(query=query, team=self.team)
        with patch(f"{_POLICY_MODULE}.has_uncalculated_cohorts", wraps=has_uncalculated_cohorts) as cohort_check:
            runner.calculate()
        assert cohort_check.call_count == 1
        assert runner._exposures_precompute_applicable() is False
        assert runner._precompute_skip_reason() == "cohort_not_calculated"

        Cohort.objects.filter(pk=cohort.pk).update(version=1, is_calculating=False)
        runner = ExperimentQueryRunner(query=query, team=self.team)
        assert runner._exposures_precompute_applicable() is True
        assert runner._precompute_skip_reason() is None


ACTIVATION_CRITERIA = {
    "activation_config": {"kind": "ExperimentEventExposureConfig", "event": "activated", "properties": []},
}

OLD_ENOUGH = datetime(2026, 4, 29, 0, 0, 0)
TOO_YOUNG = datetime(2026, 4, 30, 6, 0, 0)


@override_settings(IN_UNIT_TESTING=True)
@time_machine.travel("2026-04-30T12:00:00Z", tick=False)
class TestExposuresPrecompute(ExperimentQueryRunnerBaseTest):
    @parameterized.expand(
        [
            # name, start_date, team_enabled, criteria, mode, data_warehouse, group_type_index, reason, applicable
            ("eligible", OLD_ENOUGH, True, "none", None, "none", None, None, True),
            (
                "precomputed_mode_skips_gates",
                TOO_YOUNG,
                False,
                "none",
                PrecomputationMode.PRECOMPUTED,
                "none",
                None,
                None,
                True,
            ),
            (
                "direct_mode",
                OLD_ENOUGH,
                True,
                "none",
                PrecomputationMode.DIRECT,
                "none",
                None,
                PrecomputeSkipReason.OVERRIDE_DIRECT,
                False,
            ),
            ("team_disabled", OLD_ENOUGH, False, "none", None, "none", None, PrecomputeSkipReason.TEAM_DISABLED, False),
            ("below_min_runtime", TOO_YOUNG, True, "none", None, "none", None, PrecomputeSkipReason.MIN_RUNTIME, False),
            (
                "activation_exposures",
                OLD_ENOUGH,
                True,
                "activation",
                None,
                "none",
                None,
                PrecomputeSkipReason.ACTIVATION_CONFIG,
                False,
            ),
            (
                "uncalculated_cohort",
                OLD_ENOUGH,
                True,
                "uncalculated_cohort",
                None,
                "none",
                None,
                PrecomputeSkipReason.COHORT_NOT_CALCULATED,
                False,
            ),
            (
                "data_warehouse_joined_on_other_key",
                OLD_ENOUGH,
                True,
                "none",
                None,
                "joined_on_other_key",
                None,
                PrecomputeSkipReason.DATA_WAREHOUSE,
                False,
            ),
            (
                "data_warehouse_joined_on_person_id",
                OLD_ENOUGH,
                True,
                "none",
                None,
                "joined_on_person_id",
                None,
                None,
                True,
            ),
            (
                "data_warehouse_joined_on_person_id_flag_off",
                OLD_ENOUGH,
                True,
                "none",
                None,
                "joined_on_person_id_flag_off",
                None,
                PrecomputeSkipReason.DATA_WAREHOUSE,
                False,
            ),
            (
                "group_aggregation",
                OLD_ENOUGH,
                True,
                "none",
                None,
                "none",
                0,
                PrecomputeSkipReason.GROUP_AGGREGATION,
                False,
            ),
            (
                "precomputed_mode_with_data_warehouse",
                OLD_ENOUGH,
                True,
                "none",
                PrecomputationMode.PRECOMPUTED,
                "joined_on_other_key",
                None,
                None,
                False,
            ),
            (
                "precomputed_mode_keeps_the_data_warehouse_kill_switch",
                OLD_ENOUGH,
                True,
                "none",
                PrecomputationMode.PRECOMPUTED,
                "joined_on_person_id_flag_off",
                None,
                None,
                False,
            ),
            (
                "precomputed_mode_with_group",
                OLD_ENOUGH,
                True,
                "none",
                PrecomputationMode.PRECOMPUTED,
                "none",
                0,
                None,
                False,
            ),
        ]
    )
    def test_decisions(
        self,
        _name: str,
        start_date: datetime,
        team_enabled: bool,
        criteria: str,
        mode: PrecomputationMode | None,
        data_warehouse: str,
        group_type_index: int | None,
        expected_reason: PrecomputeSkipReason | None,
        expected_applicable: bool,
    ) -> None:
        experiment = self.create_experiment(feature_flag=self.create_feature_flag(), start_date=start_date)
        if criteria == "activation":
            experiment.exposure_criteria = ACTIVATION_CRITERIA
        elif criteria == "uncalculated_cohort":
            cohort = Cohort.objects.create(team=self.team, name="fresh cohort", is_calculating=True)
            experiment.exposure_criteria = _cohort_exposure_criteria(cohort.pk)
        if team_enabled:
            self._enable_precomputation()
        else:
            self._disable_precomputation()

        precompute = ExposuresPrecompute(
            team=self.team,
            team_experiments_config=get_or_create_team_extension(self.team, TeamExperimentsConfig),
            experiment=experiment,
            window_start=experiment.start_date,
            window_end=datetime(2026, 4, 30, 12, 0, 0, tzinfo=UTC),
            exposure_criteria=experiment.exposure_criteria,
            cohort_filter_sources=(),
            precomputation_mode=mode,
            is_data_warehouse_query=data_warehouse != "none",
            group_type_index=group_type_index,
            data_warehouse_joins_on_person_id=data_warehouse.startswith("joined_on_person_id"),
        )

        with patch.object(
            ExposuresPrecompute, "data_warehouse_flag_enabled", return_value=not data_warehouse.endswith("flag_off")
        ):
            assert precompute.ineligibility_reason() == expected_reason
            assert precompute.applicable is expected_applicable

    @parameterized.expand(
        [
            ("precomputed_mode_passes_through", TOO_YOUNG, PrecomputationMode.PRECOMPUTED, False, None, True),
            ("metric_cohorts_are_checked", OLD_ENOUGH, None, True, PrecomputeSkipReason.COHORT_NOT_CALCULATED, False),
        ]
    )
    def test_query_runner_wiring(
        self,
        _name: str,
        start_date: datetime,
        mode: PrecomputationMode | None,
        metric_has_uncalculated_cohort: bool,
        expected_reason: PrecomputeSkipReason | None,
        expected_applicable: bool,
    ) -> None:
        experiment = self.create_experiment(feature_flag=self.create_feature_flag(), start_date=start_date)
        self._enable_precomputation()
        properties = []
        if metric_has_uncalculated_cohort:
            cohort = Cohort.objects.create(team=self.team, name="fresh cohort", is_calculating=True)
            properties = [{"key": "id", "type": "cohort", "value": cohort.pk}]
        metric = ExperimentMeanMetric(source=EventsNode(event="purchase", properties=properties))
        query = ExperimentQuery(
            experiment_id=experiment.id, kind="ExperimentQuery", metric=metric, precomputation_mode=mode
        )
        runner = ExperimentQueryRunner(query=query, team=self.team)

        assert runner._precompute_skip_reason() == expected_reason
        assert runner._exposures_precompute_applicable() is expected_applicable
