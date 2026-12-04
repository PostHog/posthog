from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from posthog.test.base import (
    _create_event,
    _create_person,
    create_person_id_override_by_distinct_id,
    flush_persons_and_events,
)
from unittest.mock import patch

from django.forms.models import model_to_dict
from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    Breakdown,
    BreakdownFilter,
    EventsNode,
    ExperimentExposureQuery,
    ExperimentFunnelMetric,
    ExperimentMeanMetric,
    ExperimentMetricMathType,
    ExperimentQuery,
    ExperimentQueryResponse,
    ExperimentRatioMetric,
    ExperimentRetentionMetric,
    FunnelConversionWindowTimeUnit,
    IntervalType,
    PersonsOnEventsMode,
    StartHandling,
)

from posthog.hogql.constants import MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY, get_default_hogql_global_settings

from posthog.clickhouse.client import sync_execute
from posthog.errors import CHQueryErrorTooManyBytes
from posthog.exceptions import ClickHouseAtCapacity
from posthog.hogql_queries.utils.query_date_range import QueryDateRange

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import (
    LazyComputationResult,
    LazyComputationTable,
    _get_insert_settings,
    ensure_precomputed,
)
from products.analytics_platform.backend.models import PreaggregationJob
from products.experiments.backend.facade.enums import ExposuresPath
from products.experiments.backend.hogql_queries.base_query_utils import experiment_window
from products.experiments.backend.hogql_queries.error_handling import classify_experiment_query_error
from products.experiments.backend.hogql_queries.experiment_exposures_query_runner import ExperimentExposuresQueryRunner
from products.experiments.backend.hogql_queries.experiment_query_builder import (
    ExperimentQueryBuilder,
    get_exposure_config_params_for_builder,
)
from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner
from products.experiments.backend.hogql_queries.exposure_query_logic import get_entity_key
from products.experiments.backend.hogql_queries.metric_events_precompute import RatioPrecomputeResults
from products.experiments.backend.hogql_queries.precompute_policy import PRECOMPUTE_MAX_WINDOW_DAYS
from products.experiments.backend.hogql_queries.test.experiment_query_runner.base import ExperimentQueryRunnerBaseTest

NOT_READY = LazyComputationResult(ready=False, job_ids=[])
PRECOMPUTED_EXPOSURES = LazyComputationResult(ready=True, job_ids=[uuid4()])
OUT_OF_MEMORY = LazyComputationResult(ready=False, job_ids=[], memory_exceeded=True)
POOL_FULL = LazyComputationResult(ready=False, job_ids=[], capacity_rejected=True)
BYTE_CAPPED = LazyComputationResult(ready=False, job_ids=[], bytes_exceeded=True)
FUNNEL = ExperimentFunnelMetric(series=[EventsNode(event="purchase")])
RATIO = ExperimentRatioMetric(
    numerator=EventsNode(event="purchase", math=ExperimentMetricMathType.SUM, math_property="amount"),
    denominator=EventsNode(event="purchase"),
)


@override_settings(IN_UNIT_TESTING=True)
class TestExperimentExposurePreaggregation(ExperimentQueryRunnerBaseTest):
    def _create_exposure_event(self, distinct_id, feature_flag, variant, timestamp):
        _create_event(
            team=self.team,
            event="$feature_flag_called",
            distinct_id=distinct_id,
            timestamp=timestamp,
            properties={
                f"$feature/{feature_flag.key}": variant,
                "$feature_flag_response": variant,
                "$feature_flag": feature_flag.key,
            },
        )

    def _run_experiment(self, experiment, metric) -> ExperimentQueryResponse:
        query = ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric)
        runner = ExperimentQueryRunner(query=query, team=self.team)
        return cast(ExperimentQueryResponse, runner.calculate())

    def _build_lazy_computation_builder(self, experiment, feature_flag, metric) -> ExperimentQueryBuilder:
        exposure_params = get_exposure_config_params_for_builder(experiment.exposure_criteria, experiment.start_date)
        as_of = experiment.end_date or datetime.now(UTC)
        date_range = experiment_window(experiment, self.team, as_of)
        return ExperimentQueryBuilder(
            team=self.team,
            feature_flag_key=feature_flag.key,
            exposure_config=exposure_params.exposure_config,
            filter_test_accounts=exposure_params.filter_test_accounts,
            multiple_variant_handling=exposure_params.multiple_variant_handling,
            variants=[v["key"] for v in feature_flag.variants],
            date_range_query=QueryDateRange(
                date_range=date_range, team=self.team, interval=IntervalType.DAY, now=as_of
            ),
            entity_key=get_entity_key(feature_flag.filters.get("aggregation_group_type_index")),
            metric=metric,
        )

    def _lazy_computed_and_compare(
        self, experiment, feature_flag, metric
    ) -> tuple[ExperimentQueryResponse, ExperimentQueryResponse]:
        """Run the same experiment through both paths and assert identical results."""
        # Path A: direct events scan
        self._disable_precomputation()
        experiment.save()
        direct_result = self._run_experiment(experiment, metric)

        # Lazy-compute exposures
        builder = self._build_lazy_computation_builder(experiment, feature_flag, metric)
        query_string, placeholders = builder.get_exposure_query_for_precomputation()
        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=experiment.start_date,
            time_range_end=experiment.end_date,
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )

        # Path B: lazy-computed
        self._enable_precomputation()
        experiment.save()
        lazy_result = self._run_experiment(experiment, metric)

        assert direct_result.baseline is not None
        assert lazy_result.baseline is not None
        assert direct_result.baseline.key == lazy_result.baseline.key
        assert direct_result.baseline.number_of_samples == lazy_result.baseline.number_of_samples
        assert direct_result.baseline.sum == lazy_result.baseline.sum

        assert direct_result.variant_results is not None
        assert lazy_result.variant_results is not None
        assert len(direct_result.variant_results) == len(lazy_result.variant_results)
        for i in range(len(direct_result.variant_results)):
            assert direct_result.variant_results[i].key == lazy_result.variant_results[i].key
            assert (
                direct_result.variant_results[i].number_of_samples == lazy_result.variant_results[i].number_of_samples
            )
            assert direct_result.variant_results[i].sum == lazy_result.variant_results[i].sum

        return direct_result, lazy_result

    def test_lazy_computed_results_match_direct_scan(self):
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        for i in range(5):
            _create_person(distinct_ids=[f"user_control_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"user_control_{i}", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"user_control_{i}",
                timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "control"},
            )

        for i in range(7):
            _create_person(distinct_ids=[f"user_test_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"user_test_{i}", feature_flag, "test", datetime(2024, 1, 2, 14, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"user_test_{i}",
                timestamp=datetime(2024, 1, 2, 15, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "test"},
            )

        direct_result, lazy_result = self._lazy_computed_and_compare(experiment, feature_flag, metric)
        assert direct_result.baseline is not None
        assert direct_result.baseline.number_of_samples == 5
        assert direct_result.variant_results is not None
        assert direct_result.variant_results[0].number_of_samples == 7

    def test_frozen_band_jobs_capped_at_max_window_days(self):
        feature_flag = self.create_feature_flag(key="window-cap-test")
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 31),
        )

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        for variant in ("control", "test"):
            _create_person(distinct_ids=[f"cap_user_{variant}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"cap_user_{variant}", feature_flag, variant, datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
            )

        self._enable_precomputation()
        response = self._run_experiment(experiment, metric)
        assert response.baseline is not None

        jobs = list(PreaggregationJob.objects.filter(team=self.team, status=PreaggregationJob.Status.READY))
        assert len(jobs) > 1
        widths = [(job.time_range_end - job.time_range_start).days for job in jobs]
        assert max(widths) <= PRECOMPUTE_MAX_WINDOW_DAYS
        assert min(job.time_range_start for job in jobs) == datetime(2024, 1, 1, tzinfo=UTC)
        assert max(job.time_range_end for job in jobs) >= datetime(2024, 1, 31, tzinfo=UTC)

    def _spy_insert_settings_by_table(self, run: Callable[[], Any]) -> dict[str, list[dict]]:
        """Run `run` with the executor's sync_execute spied, returning INSERT settings keyed by target table."""
        with patch(
            "products.analytics_platform.backend.lazy_computation.lazy_computation_executor.sync_execute",
            side_effect=sync_execute,
        ) as spy_execute:
            run()
        by_table: dict[str, list[dict]] = {}
        for call in spy_execute.call_args_list:
            sql = str(call.args[0]).lstrip()
            if not sql.startswith("INSERT"):
                continue
            table = sql.removeprefix("INSERT INTO ").split(" ")[0]
            by_table.setdefault(table, []).append(call.kwargs["settings"])
        return by_table

    def test_precompute_inserts_spill_group_by_to_disk(self):
        # Covers all three ensure_precomputed call sites: the metric runner's exposures and
        # metric_events builds (funnel metric), and the exposures timeline runner's build
        # (separate experiment, so it can't reuse the first runner's cached jobs).
        feature_flag = self.create_feature_flag(key="spill-test")
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 3),
        )
        metric = ExperimentFunnelMetric(series=[EventsNode(event="purchase")])
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        timeline_flag = self.create_feature_flag(key="spill-timeline-test")
        timeline_experiment = self.create_experiment(
            feature_flag=timeline_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 3),
        )

        for flag, user in ((feature_flag, "spill_user"), (timeline_flag, "spill_timeline_user")):
            _create_person(distinct_ids=[user], team_id=self.team.pk)
            self._create_exposure_event(user, flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC))

        self._enable_precomputation()

        metric_run_settings = self._spy_insert_settings_by_table(lambda: self._run_experiment(experiment, metric))

        def run_timeline() -> None:
            query = ExperimentExposureQuery(
                kind="ExperimentExposureQuery",
                experiment_id=timeline_experiment.id,
                experiment_name=timeline_experiment.name,
                feature_flag=model_to_dict(timeline_flag),
                holdout=None,
                start_date=timeline_experiment.start_date.isoformat(),
                end_date=timeline_experiment.end_date.isoformat(),
                exposure_criteria=timeline_experiment.exposure_criteria,
            )
            ExperimentExposuresQueryRunner(team=self.team, query=query).calculate()

        timeline_run_settings = self._spy_insert_settings_by_table(run_timeline)

        # One insert batch per call site: exposures + metric_events from the metric runner,
        # exposures from the timeline runner.
        assert set(metric_run_settings) == {
            "experiment_exposures_preaggregated",
            "experiment_metric_events_preaggregated",
        }
        assert set(timeline_run_settings) == {"experiment_exposures_preaggregated"}
        for settings_by_table in (metric_run_settings, timeline_run_settings):
            for settings_list in settings_by_table.values():
                assert all(
                    settings["max_bytes_before_external_group_by"] == MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY
                    for settings in settings_list
                )

    def test_group_aggregated_experiment_skips_precompute(self):
        # Group-aggregated builds always fail on ClickHouse (the INSERT can't resolve the
        # materialized $group_N column), so the runners must not submit them at all.
        feature_flag = self.create_feature_flag(key="group-agg-test")
        feature_flag.filters["aggregation_group_type_index"] = 0
        feature_flag.save()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 3),
        )
        metric = ExperimentFunnelMetric(series=[EventsNode(event="purchase")])
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"
        for variant, group_key in (("control", "org:1"), ("test", "org:2")):
            user = f"group_user_{variant}"
            _create_person(distinct_ids=[user], team_id=self.team.pk)
            _create_event(
                team=self.team,
                event="$feature_flag_called",
                distinct_id=user,
                timestamp=datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC),
                properties={
                    feature_flag_property: variant,
                    "$feature_flag_response": variant,
                    "$feature_flag": feature_flag.key,
                    "$group_0": group_key,
                },
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=user,
                timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: variant, "$group_0": group_key},
            )

        self._enable_precomputation()

        query = ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric)
        runner = ExperimentQueryRunner(query=query, team=self.team)
        result = cast(ExperimentQueryResponse, runner.calculate())

        assert result.baseline is not None
        assert runner._precompute_skip_reason() == "group_aggregation"
        assert PreaggregationJob.objects.count() == 0

        # Query dict without the group index in its filters — the runner must gate on the
        # DB flag, not on whatever feature_flag shape the caller happened to pass.
        flag_dict = model_to_dict(feature_flag)
        flag_dict["filters"] = {k: v for k, v in flag_dict["filters"].items() if k != "aggregation_group_type_index"}
        exposure_query = ExperimentExposureQuery(
            kind="ExperimentExposureQuery",
            experiment_id=experiment.id,
            experiment_name=experiment.name,
            feature_flag=flag_dict,
            holdout=None,
            start_date=experiment.start_date.isoformat(),
            end_date=experiment.end_date.isoformat(),
            exposure_criteria=experiment.exposure_criteria,
        )
        ExperimentExposuresQueryRunner(team=self.team, query=exposure_query).calculate()

        assert PreaggregationJob.objects.count() == 0

    def test_lazy_computed_results_match_direct_scan_multiple_jobs(self):
        feature_flag = self.create_feature_flag(key="multi-job-test")
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        # 3 control users on Jan 2
        for i in range(3):
            _create_person(distinct_ids=[f"mj_control_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"mj_control_{i}", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"mj_control_{i}",
                timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "control"},
            )

        # 3 test users on Jan 4
        for i in range(3):
            _create_person(distinct_ids=[f"mj_test_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"mj_test_{i}", feature_flag, "test", datetime(2024, 1, 4, 14, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"mj_test_{i}",
                timestamp=datetime(2024, 1, 4, 15, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "test"},
            )

        # 1 user with exposures on BOTH Jan 2 and Jan 4 (spans two jobs)
        _create_person(distinct_ids=["mj_both_days"], team_id=self.team.pk)
        self._create_exposure_event("mj_both_days", feature_flag, "control", datetime(2024, 1, 2, 10, 0, 0, tzinfo=UTC))
        self._create_exposure_event("mj_both_days", feature_flag, "control", datetime(2024, 1, 4, 10, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="mj_both_days",
            timestamp=datetime(2024, 1, 2, 11, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # Lazy-computing in two phases forces multiple jobs
        builder = self._build_lazy_computation_builder(experiment, feature_flag, metric)
        query_string, placeholders = builder.get_exposure_query_for_precomputation()

        # Phase 1: lazy-compute Jan 1-3
        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )

        # Phase 2: lazy-compute Jan 1-5 (finds Jan 1-3 already covered, creates second job for Jan 3-5)
        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 5, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )

        # Run through runner with lazy computation enabled
        self._enable_precomputation()
        experiment.save()
        lazy_result = self._run_experiment(experiment, metric)

        # Run through runner without lazy computation
        self._disable_precomputation()
        experiment.save()
        direct_result = self._run_experiment(experiment, metric)

        # Both paths should produce identical results
        assert direct_result.baseline is not None
        assert lazy_result.baseline is not None
        assert direct_result.baseline.number_of_samples == lazy_result.baseline.number_of_samples
        assert direct_result.baseline.sum == lazy_result.baseline.sum

        assert direct_result.variant_results is not None
        assert lazy_result.variant_results is not None
        for i in range(len(direct_result.variant_results)):
            assert (
                direct_result.variant_results[i].number_of_samples == lazy_result.variant_results[i].number_of_samples
            )
            assert direct_result.variant_results[i].sum == lazy_result.variant_results[i].sum

        # 4 control (3 + 1 both_days) and 3 test
        assert direct_result.baseline.number_of_samples == 4
        assert direct_result.variant_results[0].number_of_samples == 3

    def test_multiple_variant_handling_exclude_tags_multi_variant_user(self):
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )
        self._enable_precomputation()

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        # 1 user sees "control" on Jan 2, then "test" on Jan 4
        _create_person(distinct_ids=["switcher"], team_id=self.team.pk)
        self._create_exposure_event("switcher", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC))
        self._create_exposure_event("switcher", feature_flag, "test", datetime(2024, 1, 4, 12, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="switcher",
            timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # 1 normal control user
        _create_person(distinct_ids=["normal_control"], team_id=self.team.pk)
        self._create_exposure_event(
            "normal_control", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
        )
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="normal_control",
            timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # 1 normal test user
        _create_person(distinct_ids=["normal_test"], team_id=self.team.pk)
        self._create_exposure_event("normal_test", feature_flag, "test", datetime(2024, 1, 4, 12, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="normal_test",
            timestamp=datetime(2024, 1, 4, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "test"},
        )

        # Lazy-compute in two phases so "switcher" ends up in two separate jobs with different variants
        builder = self._build_lazy_computation_builder(experiment, feature_flag, metric)
        query_string, placeholders = builder.get_exposure_query_for_precomputation()

        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )
        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 5, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )

        result = self._run_experiment(experiment, metric)

        # Default handling is EXCLUDE: "switcher" is tagged $multiple and filtered out
        # So we should see 1 control + 1 test
        assert result.baseline is not None
        assert result.baseline.number_of_samples == 1
        assert result.variant_results is not None
        assert result.variant_results[0].number_of_samples == 1

    def test_multiple_variant_handling_first_seen_keeps_multi_variant_user(self):
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )
        self._enable_precomputation()
        experiment.exposure_criteria = {"multiple_variant_handling": "first_seen"}

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        # 1 user sees "control" on Jan 2, then "test" on Jan 4
        _create_person(distinct_ids=["switcher"], team_id=self.team.pk)
        self._create_exposure_event("switcher", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC))
        self._create_exposure_event("switcher", feature_flag, "test", datetime(2024, 1, 4, 12, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="switcher",
            timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # 1 normal control user
        _create_person(distinct_ids=["normal_control"], team_id=self.team.pk)
        self._create_exposure_event(
            "normal_control", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
        )
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="normal_control",
            timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # 1 normal test user
        _create_person(distinct_ids=["normal_test"], team_id=self.team.pk)
        self._create_exposure_event("normal_test", feature_flag, "test", datetime(2024, 1, 4, 12, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="normal_test",
            timestamp=datetime(2024, 1, 4, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "test"},
        )

        # Lazy-compute in two phases so "switcher" ends up in two separate jobs with different variants
        builder = self._build_lazy_computation_builder(experiment, feature_flag, metric)
        query_string, placeholders = builder.get_exposure_query_for_precomputation()

        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 3, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )
        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 5, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )

        result = self._run_experiment(experiment, metric)

        # FIRST_SEEN: "switcher" keeps their first variant (control)
        # So: 2 control (switcher + normal_control) + 1 test (normal_test)
        assert result.baseline is not None
        assert result.baseline.number_of_samples == 2
        assert result.variant_results is not None
        assert result.variant_results[0].number_of_samples == 1

    def test_filters_exposures_by_experiment_date_range(self):
        """Test that precomputed jobs covering broader time ranges are filtered to experiment dates."""
        feature_flag = self.create_feature_flag(key="date-filter-test")
        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        feature_flag_property = f"$feature/{feature_flag.key}"

        # Create exposures before experiment starts (Jan 2-3)
        for i in range(3):
            _create_person(distinct_ids=[f"early_control_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"early_control_{i}", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"early_control_{i}",
                timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "control"},
            )

        for i in range(4):
            _create_person(distinct_ids=[f"early_test_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"early_test_{i}", feature_flag, "test", datetime(2024, 1, 3, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"early_test_{i}",
                timestamp=datetime(2024, 1, 3, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "test"},
            )

        # Create exposures during experiment (Jan 6-7)
        for i in range(2):
            _create_person(distinct_ids=[f"valid_control_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"valid_control_{i}", feature_flag, "control", datetime(2024, 1, 6, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"valid_control_{i}",
                timestamp=datetime(2024, 1, 6, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "control"},
            )

        for i in range(3):
            _create_person(distinct_ids=[f"valid_test_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"valid_test_{i}", feature_flag, "test", datetime(2024, 1, 7, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"valid_test_{i}",
                timestamp=datetime(2024, 1, 7, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "test"},
            )

        # Create experiment with narrow range (Jan 5-9)
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 5),
            end_date=datetime(2024, 1, 9),
        )

        # Create precomputation job for BROAD range (Jan 1-10) - includes exposures before experiment
        builder = self._build_lazy_computation_builder(experiment, feature_flag, metric)
        query_string, placeholders = builder.get_exposure_query_for_precomputation()
        ensure_precomputed(
            team=self.team,
            insert_query=query_string,
            time_range_start=datetime(2024, 1, 1, tzinfo=UTC),
            time_range_end=datetime(2024, 1, 10, tzinfo=UTC),
            table=LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED,
            placeholders=placeholders,
        )

        self._enable_precomputation()
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        lazy_result = self._run_experiment(experiment, metric)

        # Should only count users exposed during experiment window (Jan 5-9): 2 control + 3 test
        assert lazy_result.baseline is not None
        assert lazy_result.baseline.number_of_samples == 2, "Should only count control users from Jan 6+"
        assert lazy_result.variant_results is not None
        assert lazy_result.variant_results[0].number_of_samples == 3, "Should only count test users from Jan 7+"

    def test_insert_settings_match_hogql_defaults(self):
        """The INSERT sync_execute must use the same ClickHouse settings as
        regular HogQL queries (via execute_hogql_query), except for
        INSERT-specific overrides like readonly, max_execution_time,
        insert_quorum, and load_balancing."""
        hogql_settings = get_default_hogql_global_settings(team_id=self.team.id).model_dump(exclude_none=True)
        insert_settings = _get_insert_settings(self.team.id, LazyComputationTable.EXPERIMENT_EXPOSURES_PREAGGREGATED)

        # These are intentionally different for INSERTs
        intentional_overrides = {"readonly", "max_execution_time", "insert_quorum", "load_balancing"}

        for key, hogql_value in hogql_settings.items():
            if key in intentional_overrides:
                continue
            assert key in insert_settings, f"HogQL default setting '{key}' missing from INSERT settings"
            assert insert_settings[key] == hogql_value, (
                f"Setting '{key}' differs: HogQL={hogql_value}, INSERT={insert_settings[key]}"
            )

    def test_precomputed_not_in_filter_with_null_properties(self):
        """NOT IN test-account filters must not drop users whose person property is
        unset (NULL). The INSERT sync_execute must use transform_null_in=1 — the
        same setting execute_hogql_query applies to all regular queries — so that
        NULL NOT IN (...) evaluates to TRUE rather than NULL."""
        feature_flag = self.create_feature_flag(key="null-prop-test")
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        # Set up a NOT IN test account filter on a person property
        self.team.test_account_filters = [
            {"key": "environment", "value": ["staging", "dev"], "operator": "is_not", "type": "person"}
        ]
        self.team.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        # Create users WITHOUT the "environment" property set (NULL)
        for i in range(3):
            _create_person(distinct_ids=[f"null_control_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"null_control_{i}", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"null_control_{i}",
                timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "control"},
            )

        for i in range(4):
            _create_person(distinct_ids=[f"null_test_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"null_test_{i}", feature_flag, "test", datetime(2024, 1, 2, 14, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"null_test_{i}",
                timestamp=datetime(2024, 1, 2, 15, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "test"},
            )

        # The bug only triggers when test-account filters produce a NOT IN clause,
        # which requires filterTestAccounts to be enabled on the experiment.
        experiment.exposure_criteria = {"filterTestAccounts": True}
        experiment.save()

        self._lazy_computed_and_compare(experiment, feature_flag, metric)

    def test_precomputed_variant_not_affected_by_wider_job_window(self):
        """When an experiment starts mid-day, the job window extends to the
        UTC-day boundary — earlier than the experiment start. Events in that
        extra window must not affect variant assignment. Without the fix, a
        user who had a different variant before the experiment would be
        misclassified as $multiple."""
        feature_flag = self.create_feature_flag(key="midday-start-test")
        # Experiment starts at 14:00 UTC — job window will start at 00:00 UTC
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 2, 14, 0, 0),
            end_date=datetime(2024, 1, 5),
        )

        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        # User sees "test" BEFORE the experiment starts (at 06:00 UTC, within
        # the wider job window but outside the experiment)
        _create_person(distinct_ids=["switcher"], team_id=self.team.pk)
        self._create_exposure_event("switcher", feature_flag, "test", datetime(2024, 1, 2, 6, 0, 0, tzinfo=UTC))
        # Same user sees "control" DURING the experiment (at 15:00 UTC)
        self._create_exposure_event("switcher", feature_flag, "control", datetime(2024, 1, 2, 15, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="switcher",
            timestamp=datetime(2024, 1, 2, 16, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # Normal control user during the experiment
        _create_person(distinct_ids=["normal_control"], team_id=self.team.pk)
        self._create_exposure_event(
            "normal_control", feature_flag, "control", datetime(2024, 1, 3, 12, 0, 0, tzinfo=UTC)
        )
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="normal_control",
            timestamp=datetime(2024, 1, 3, 13, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "control"},
        )

        # Normal test user during the experiment
        _create_person(distinct_ids=["normal_test"], team_id=self.team.pk)
        self._create_exposure_event("normal_test", feature_flag, "test", datetime(2024, 1, 3, 14, 0, 0, tzinfo=UTC))
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="normal_test",
            timestamp=datetime(2024, 1, 3, 15, 0, 0, tzinfo=UTC),
            properties={feature_flag_property: "test"},
        )

        # "switcher" should be counted as control (only saw control during the
        # experiment), not $multiple. So: 2 control + 1 test.
        direct_result, lazy_result = self._lazy_computed_and_compare(experiment, feature_flag, metric)
        assert direct_result.baseline is not None
        assert direct_result.baseline.number_of_samples == 2
        assert direct_result.variant_results is not None
        assert direct_result.variant_results[0].number_of_samples == 1

    def test_breakdown_scans_the_events_when_the_exposure_job_is_ready(self):
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )
        self._enable_precomputation()
        metric = ExperimentMeanMetric(
            source=EventsNode(event="purchase"),
            breakdownFilter=BreakdownFilter(breakdowns=[Breakdown(property="$browser", type="event")]),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        for variant in ("control", "test"):
            for i in range(3):
                distinct_id = f"user_{variant}_{i}"
                _create_person(distinct_ids=[distinct_id], team_id=self.team.pk)
                self._create_exposure_event(
                    distinct_id, feature_flag, variant, datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
                )
                _create_event(
                    team=self.team,
                    event="purchase",
                    distinct_id=distinct_id,
                    timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                    properties={f"$feature/{feature_flag.key}": variant, "$browser": "Chrome"},
                )

        with (
            patch.object(
                ExperimentQueryRunner,
                "_ensure_exposures_precomputed",
                return_value=LazyComputationResult(ready=True, job_ids=[uuid4()]),
            ),
            patch.object(
                ExperimentQueryRunner,
                "_ensure_metric_events_precomputed",
                return_value=LazyComputationResult(ready=False, job_ids=[]),
            ),
        ):
            runner = ExperimentQueryRunner(
                query=ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric),
                team=self.team,
            )
            result = cast(ExperimentQueryResponse, runner.calculate())

        assert result.variant_results is not None
        assert result.is_precomputed is False
        assert runner.exposures_path == ExposuresPath.DIRECT_SCAN

    @parameterized.expand(
        [
            (
                "exposure_build_raises",
                "_ensure_exposures_precomputed",
                "_ensure_metric_events_precomputed",
                {"side_effect": Exception("boom")},
                ["exposure"],
            ),
            (
                "metric_events_build_raises",
                "_ensure_metric_events_precomputed",
                "_ensure_exposures_precomputed",
                {"side_effect": Exception("boom")},
                ["metric_events"],
            ),
            (
                "exposure_build_out_of_memory",
                "_ensure_exposures_precomputed",
                "_ensure_metric_events_precomputed",
                {"return_value": OUT_OF_MEMORY},
                [],
            ),
            (
                "metric_events_build_out_of_memory",
                "_ensure_metric_events_precomputed",
                "_ensure_exposures_precomputed",
                {"return_value": OUT_OF_MEMORY},
                [],
            ),
        ]
    )
    def test_falls_back_to_events_scan_on_lazy_computation_failure(
        self,
        _name: str,
        failing_method: str,
        other_method: str,
        failure: dict[str, Any],
        expected_captured_paths: list[str],
    ) -> None:
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )
        self._enable_precomputation()

        # An ordered funnel metric reaches both precomputation paths (exposures and metric events),
        # so a single test body can cover either failure by parameterizing which one raises.
        metric = ExperimentFunnelMetric(series=[EventsNode(event="purchase")])
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        feature_flag_property = f"$feature/{feature_flag.key}"

        for i in range(3):
            _create_person(distinct_ids=[f"user_control_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"user_control_{i}", feature_flag, "control", datetime(2024, 1, 2, 12, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"user_control_{i}",
                timestamp=datetime(2024, 1, 2, 13, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "control"},
            )

        for i in range(3):
            _create_person(distinct_ids=[f"user_test_{i}"], team_id=self.team.pk)
            self._create_exposure_event(
                f"user_test_{i}", feature_flag, "test", datetime(2024, 1, 2, 14, 0, 0, tzinfo=UTC)
            )
            _create_event(
                team=self.team,
                event="purchase",
                distinct_id=f"user_test_{i}",
                timestamp=datetime(2024, 1, 2, 15, 0, 0, tzinfo=UTC),
                properties={feature_flag_property: "test"},
            )

        with (
            patch.object(ExperimentQueryRunner, failing_method, **failure),
            # The non-failing path returns "not ready" so it neither errors nor hits ClickHouse,
            # keeping the assertion scoped to the single failure under test.
            patch.object(ExperimentQueryRunner, other_method, return_value=NOT_READY),
            patch(
                "products.experiments.backend.hogql_queries.experiment_query_runner.capture_exception"
            ) as mock_capture,
        ):
            runner = ExperimentQueryRunner(
                query=ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric),
                team=self.team,
            )
            result = cast(ExperimentQueryResponse, runner.calculate())

        assert result.baseline is not None
        assert result.baseline.number_of_samples == 3
        assert result.variant_results is not None
        assert result.variant_results[0].number_of_samples == 3
        assert runner.exposures_path == ExposuresPath.DIRECT_SCAN

        # The fallback keeps the query working, but a build that raised must still be surfaced
        # to error tracking rather than silently masked.
        captured_paths = [
            call.kwargs["additional_properties"]["precomputation_path"] for call in mock_capture.call_args_list
        ]
        assert captured_paths == expected_captured_paths

    @parameterized.expand(
        [
            (
                "exposures_pool_full",
                FUNNEL,
                "_ensure_exposures_precomputed",
                POOL_FULL,
                ClickHouseAtCapacity,
                "rate_limited",
                None,
            ),
            (
                "metric_events_pool_full",
                FUNNEL,
                "_ensure_metric_events_precomputed",
                POOL_FULL,
                ClickHouseAtCapacity,
                "rate_limited",
                None,
            ),
            (
                "exposures_byte_capped",
                FUNNEL,
                "_ensure_exposures_precomputed",
                BYTE_CAPPED,
                CHQueryErrorTooManyBytes,
                "byte_limit",
                ExposuresPath.DIRECT_SCAN,
            ),
            (
                "metric_events_byte_capped",
                FUNNEL,
                "_ensure_metric_events_precomputed",
                BYTE_CAPPED,
                CHQueryErrorTooManyBytes,
                "byte_limit",
                ExposuresPath.PRECOMPUTED,
            ),
            (
                "ratio_side_byte_capped",
                RATIO,
                "_ensure_ratio_metric_events_precomputed",
                RatioPrecomputeResults(numerator=POOL_FULL, denominator=BYTE_CAPPED),
                CHQueryErrorTooManyBytes,
                "byte_limit",
                ExposuresPath.PRECOMPUTED,
            ),
        ]
    )
    def test_raises_instead_of_falling_back_when_the_build_cannot_succeed(
        self,
        _name: str,
        metric: ExperimentFunnelMetric | ExperimentRatioMetric,
        failed_method: str,
        failed_result: LazyComputationResult | RatioPrecomputeResults,
        expected_error: type[Exception],
        expected_error_type: str,
        expected_exposures_path: ExposuresPath | None,
    ) -> None:
        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 5),
        )
        self._enable_precomputation()
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        build_results: dict[str, LazyComputationResult | RatioPrecomputeResults] = {
            "_ensure_exposures_precomputed": PRECOMPUTED_EXPOSURES,
            "_ensure_metric_events_precomputed": NOT_READY,
            "_ensure_ratio_metric_events_precomputed": RatioPrecomputeResults(
                numerator=NOT_READY, denominator=NOT_READY
            ),
            failed_method: failed_result,
        }
        for method, build_result in build_results.items():
            self.enterContext(patch.object(ExperimentQueryRunner, method, return_value=build_result))
        direct_scan = self.enterContext(
            patch("products.experiments.backend.hogql_queries.experiment_query_runner.execute_hogql_query")
        )
        mock_capture = self.enterContext(
            patch("products.experiments.backend.hogql_queries.experiment_query_runner.capture_exception")
        )
        # The recalculation runs the runner this way, and classifies the raw error it gets.
        runner = ExperimentQueryRunner(
            query=ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric),
            team=self.team,
            user_facing=False,
        )

        with self.assertRaises(expected_error) as raised:
            runner.calculate()

        direct_scan.assert_not_called()
        assert classify_experiment_query_error(raised.exception) == expected_error_type
        # metric_errors stores this path, and the metric calculation health check words the failure by it.
        assert runner.exposures_path == expected_exposures_path
        # A full pool and the byte limit of a window are not a broken precompute path.
        mock_capture.assert_not_called()

    @parameterized.expand(
        [
            ("mean", ExperimentMeanMetric(source=EventsNode(event="purchase", math=ExperimentMetricMathType.TOTAL))),
            ("funnel", ExperimentFunnelMetric(series=[EventsNode(event="purchase")])),
            (
                "retention",
                ExperimentRetentionMetric(
                    start_event=EventsNode(event="signup"),
                    completion_event=EventsNode(event="purchase"),
                    retention_window_start=0,
                    retention_window_end=7,
                    retention_window_unit=FunnelConversionWindowTimeUnit.DAY,
                    start_handling=StartHandling.FIRST_SEEN,
                ),
            ),
        ]
    )
    def test_person_merged_after_the_build_counts_once(self, _name, metric):
        self.enterContext(
            patch(
                "products.experiments.backend.hogql_queries.experiment_query_builder.precompute_person_resolution_enabled",
                return_value=True,
            )
        )
        self.team.modifiers = {"personsOnEventsMode": PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS}
        self.team.save()

        feature_flag = self.create_feature_flag()
        experiment = self.create_experiment(
            feature_flag=feature_flag,
            start_date=datetime(2024, 1, 1),
            end_date=datetime(2024, 1, 10),
        )
        experiment.metrics = [metric.model_dump(mode="json")]
        experiment.save()

        def create_user(distinct_id: str, variant: str | None, converts: bool) -> None:
            _create_person(distinct_ids=[distinct_id], team_id=self.team.pk)
            if variant is not None:
                self._create_exposure_event(distinct_id, feature_flag, variant, datetime(2024, 1, 2, 12, 0, tzinfo=UTC))
            if converts:
                for event, day in (("signup", 3), ("purchase", 4)):
                    _create_event(
                        team=self.team,
                        event=event,
                        distinct_id=distinct_id,
                        timestamp=datetime(2024, 1, day, 12, 0, tzinfo=UTC),
                    )

        create_user("control_0", "control", converts=True)
        create_user("control_1", "control", converts=True)
        # Each pair is one user seen under two distinct ids, merged only after the build.
        # The exposure is on the anonymous id and the conversion on the identified id.
        create_user("anon_exposed", "test", converts=False)
        create_user("identified_converts", None, converts=True)
        # The conversion is on the anonymous id and the exposure on the identified id.
        create_user("anon_converts", None, converts=True)
        create_user("identified_exposed", "test", converts=False)
        # Both ids are exposed, and only the identified id starts.
        create_user("anon_exposed_twice", "test", converts=False)
        create_user("identified_exposed_twice", "test", converts=False)
        _create_event(
            team=self.team,
            event="signup",
            distinct_id="identified_exposed_twice",
            timestamp=datetime(2024, 1, 3, 12, 0, tzinfo=UTC),
        )
        flush_persons_and_events()

        def run(use_precomputation: bool) -> ExperimentQueryResponse:
            if use_precomputation:
                self._enable_precomputation()
            else:
                self._disable_precomputation()
            runner = ExperimentQueryRunner(
                query=ExperimentQuery(experiment_id=experiment.id, kind="ExperimentQuery", metric=metric),
                team=self.team,
            )
            response = cast(ExperimentQueryResponse, runner.calculate())
            assert runner._is_precomputed is use_precomputation
            assert runner._metric_events_precomputed is use_precomputation
            return response

        run(use_precomputation=True)
        jobs_after_build = set(PreaggregationJob.objects.values_list("id", flat=True))

        for anonymous_id, identified_id in (
            ("anon_exposed", "identified_converts"),
            ("anon_converts", "identified_exposed"),
            ("anon_exposed_twice", "identified_exposed_twice"),
        ):
            create_person_id_override_by_distinct_id(anonymous_id, identified_id, self.team.pk)

        precomputed_result = run(use_precomputation=True)
        assert set(PreaggregationJob.objects.values_list("id", flat=True)) == jobs_after_build
        direct_result = run(use_precomputation=False)

        for result in (precomputed_result, direct_result):
            assert result.variant_results is not None
            assert result.variant_results[0].number_of_samples == 3
            assert result.variant_results[0].sum == 2
