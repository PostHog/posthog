import pydantic

from posthog.schema import (
    ExperimentFunnelMetric,
    ExperimentMeanMetric,
    ExperimentQueryResponse,
    ExperimentStatsBaseValidated,
)

from posthog.exceptions_capture import capture_exception

from products.experiments.backend.facade.enums import ExperimentResultConfigurationStatus
from products.experiments.backend.health.context import PreExposure, PreExposureVariant, PrimaryMetric
from products.experiments.backend.health.metric_windows import window_seconds_of
from products.experiments.backend.hogql_queries.cuped_config import CupedQueryConfig
from products.experiments.backend.hogql_queries.utils import (
    apply_cuped_adjustment_if_enabled,
    metric_variant_to_statistic,
)
from products.experiments.backend.logic.result_stats import MetricResultStats
from products.experiments.backend.metric_calculation.config import (
    MetricCalculationConfig,
    build_primary_calculation_configs,
    calculation_metric_name,
)
from products.experiments.backend.metric_calculation.results import MetricResultStore
from products.experiments.backend.metric_resolution import ExperimentMetric, build_metric
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.running_time_target import as_stats_base, running_time_target
from products.experiments.stats.shared.statistics import SampleMeanStatistic, StatisticError


def load_primary_metric(experiment: Experiment, *, team_config: TeamExperimentsConfig) -> PrimaryMetric | None:
    """
    The first primary metric of a launched experiment with its current stored result, or None. Never raises: the
    checks that read it then report that they couldn't check.
    """
    if not experiment.is_launched:
        return None
    try:
        return _load_primary_metric(experiment, team_config)
    except Exception as error:
        capture_exception(error)
        return None


def _load_primary_metric(experiment: Experiment, team_config: TeamExperimentsConfig) -> PrimaryMetric | None:
    calculation_config = next(iter(build_primary_calculation_configs(experiment, team_config=team_config)), None)
    if calculation_config is None:
        return None
    metric_type = calculation_config.definition.get("metric_type")
    store = MetricResultStore(experiment_id=experiment.id)
    stored = store.current_stored_response(calculation_config)
    response = stored.response if stored is not None else None
    return PrimaryMetric(
        name=calculation_metric_name(experiment, calculation_config),
        is_funnel=metric_type == "funnel",
        target=running_time_target(
            experiment, team_config=team_config, calculation_config=calculation_config, response=response
        ),
        result=MetricResultStats.from_response(response, is_quantile=metric_type == "quantile")
        if response is not None
        else None,
        # A definition that doesn't parse has no stored result, so its window decides nothing.
        window_seconds=window_seconds_of(calculation_config.definition) or 0,
        exposures=_exposures(response),
        significance=store.significance_history(calculation_config) if response is not None else None,
        sequential_testing=calculation_config.settings.sequential_testing,
        result_from_earlier_settings=stored is not None
        and stored.configuration_status == ExperimentResultConfigurationStatus.PREVIOUS,
        pre_exposure=_pre_exposure(calculation_config, response) if response is not None else None,
    )


def _exposures(response: ExperimentQueryResponse | None) -> int | None:
    if response is None or response.baseline is None:
        return None
    return response.baseline.number_of_samples + sum(
        variant.number_of_samples for variant in response.variant_results or []
    )


def _pre_exposure(calculation_config: MetricCalculationConfig, response: ExperimentQueryResponse) -> PreExposure | None:
    """The CUPED covariate of each variant, which the calculation stores only when CUPED ran on the metric."""
    baseline = response.baseline
    if baseline is None or baseline.covariate_sum is None:
        return None
    variants = [as_stats_base(variant) for variant in response.variant_results or []]
    try:
        metric: ExperimentMetric | None = build_metric(calculation_config.definition)
    except (KeyError, TypeError, pydantic.ValidationError):
        metric = None
    return PreExposure(
        lookback_days=calculation_config.settings.cuped.lookback_days,
        baseline=_pre_exposure_variant(baseline, cuped_shift=None),
        variants=tuple(
            _pre_exposure_variant(
                variant, cuped_shift=_cuped_shift(metric, baseline, variant) if metric is not None else None
            )
            for variant in variants
        ),
    )


def _pre_exposure_variant(stats: ExperimentStatsBaseValidated, *, cuped_shift: float | None) -> PreExposureVariant:
    return PreExposureVariant(
        key=stats.key,
        number_of_samples=stats.number_of_samples,
        sum=stats.covariate_sum or 0.0,
        sum_squares=stats.covariate_sum_squares or 0.0,
        cuped_shift=cuped_shift,
    )


def _cuped_shift(
    metric: ExperimentMetric, baseline: ExperimentStatsBaseValidated, variant: ExperimentStatsBaseValidated
) -> float | None:
    """The percentage points that CUPED adds to the variant's relative difference from the control, from the same
    adjustment that the results run. The results page divides both differences by the control's raw mean."""
    if not isinstance(metric, ExperimentMeanMetric | ExperimentFunnelMetric) or variant.covariate_sum is None:
        return None
    try:
        adjustment = apply_cuped_adjustment_if_enabled(
            metric,
            CupedQueryConfig(enabled=True),
            metric_variant_to_statistic(metric, variant),
            metric_variant_to_statistic(metric, baseline),
            variant,
            baseline,
        )
        relative_base = adjustment.relative_effect_baseline
        # Without a relative baseline, the adjustment returned the statistics unchanged.
        if relative_base is None:
            return 0.0
        treatment, control = adjustment.test_stat, adjustment.control_stat
        if not isinstance(treatment, SampleMeanStatistic) or not isinstance(control, SampleMeanStatistic):
            return None
        raw_difference = variant.sum / variant.number_of_samples - baseline.sum / baseline.number_of_samples
        return (treatment.mean - control.mean - raw_difference) / relative_base.mean * 100
    except (StatisticError, ArithmeticError):
        return None
