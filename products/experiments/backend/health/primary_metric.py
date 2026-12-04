from posthog.schema import ExperimentQueryResponse

from posthog.exceptions_capture import capture_exception

from products.experiments.backend.facade.enums import ExperimentResultConfigurationStatus
from products.experiments.backend.health.context import PrimaryMetric
from products.experiments.backend.health.metric_windows import window_seconds_of
from products.experiments.backend.logic.result_stats import MetricResultStats
from products.experiments.backend.metric_calculation.config import (
    build_primary_calculation_configs,
    calculation_metric_name,
)
from products.experiments.backend.metric_calculation.results import MetricResultStore
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.running_time_target import running_time_target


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
        result_from_earlier_settings=stored is not None
        and stored.configuration_status == ExperimentResultConfigurationStatus.PREVIOUS,
    )


def _exposures(response: ExperimentQueryResponse | None) -> int | None:
    if response is None or response.baseline is None:
        return None
    return response.baseline.number_of_samples + sum(
        variant.number_of_samples for variant in response.variant_results or []
    )
