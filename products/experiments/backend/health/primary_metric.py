from typing import Any

from pydantic import ValidationError

from posthog.schema import ExperimentQueryResponse

from posthog.exceptions_capture import capture_exception

from products.experiments.backend.health.context import PrimaryMetric
from products.experiments.backend.hogql_queries.experiment_metric_values import get_maturity_window_seconds
from products.experiments.backend.logic.result_stats import MetricResultStats
from products.experiments.backend.metric_calculation.config import (
    build_primary_calculation_configs,
    calculation_metric_name,
)
from products.experiments.backend.metric_calculation.results import MetricResultStore
from products.experiments.backend.metric_resolution import build_metric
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
    response = store.current_response(calculation_config)
    return PrimaryMetric(
        name=calculation_metric_name(experiment, calculation_config),
        is_funnel=metric_type == "funnel",
        target=running_time_target(
            experiment, team_config=team_config, calculation_config=calculation_config, response=response
        ),
        result=MetricResultStats.from_response(response, is_quantile=metric_type == "quantile")
        if response is not None
        else None,
        window_seconds=_window_seconds(calculation_config.definition),
        exposures=_exposures(response),
        significance=store.significance_history(calculation_config) if response is not None else None,
    )


def _exposures(response: ExperimentQueryResponse | None) -> int | None:
    if response is None or response.baseline is None:
        return None
    return response.baseline.number_of_samples + sum(
        variant.number_of_samples for variant in response.variant_results or []
    )


def _window_seconds(definition: dict[str, Any]) -> int:
    # A definition that doesn't parse has no stored result, and `metric_cannot_compile` reports it. Raising here would
    # leave every check of the primary metric without it.
    try:
        return get_maturity_window_seconds(build_metric(definition))
    except (KeyError, TypeError, ValidationError):
        return 0
