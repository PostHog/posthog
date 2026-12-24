from django.db.models import prefetch_related_objects

from posthog.exceptions_capture import capture_exception

from products.experiments.backend.facade.enums import ExperimentResultConfigurationStatus
from products.experiments.backend.health.context import SecondaryMetric, SecondaryMetrics
from products.experiments.backend.hogql_queries.precompute_policy import project_flag_enabled
from products.experiments.backend.hogql_queries.utils import BayesianSettings
from products.experiments.backend.logic.result_stats import MetricResultStats
from products.experiments.backend.metric_calculation.config import (
    ExperimentCalculationSettings,
    MetricCalculationConfig,
    calculation_metric_name,
)
from products.experiments.backend.metric_calculation.results import MetricResultStore, StoredResponse
from products.experiments.backend.metric_resolution import get_metrics_for_calculation
from products.experiments.backend.models.experiment import Experiment, metric_display_rank
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig

# A kill switch, off by default: turning it on for a project stops the reads of the secondary metric results that the
# secondary significance check needs. A missing flag or a failed evaluation leaves the check on.
SECONDARY_SIGNIFICANCE_DISABLED_FLAG = "experiment-health-secondary-significance-disabled"


def secondary_significance_disabled(experiment: Experiment) -> bool:
    try:
        return project_flag_enabled(experiment.team, SECONDARY_SIGNIFICANCE_DISABLED_FLAG)
    except Exception as error:
        capture_exception(error)
        return False


def load_secondary_metrics(experiment: Experiment, *, team_config: TeamExperimentsConfig) -> SecondaryMetrics | None:
    """
    The secondary metrics of a running experiment with their current stored results, or None. Never raises: the check
    that reads them then reports that it couldn't check.
    """
    if not experiment.is_running or experiment.archived:
        return None
    try:
        return _load_secondary_metrics(experiment, team_config)
    except Exception as error:
        capture_exception(error)
        return None


def _load_secondary_metrics(experiment: Experiment, team_config: TeamExperimentsConfig) -> SecondaryMetrics:
    # `calculation_metric_name` reads the saved-metric links once per metric unless they are prefetched.
    if "experimenttosavedmetric_set" not in getattr(experiment, "_prefetched_objects_cache", {}):
        prefetch_related_objects([experiment], "experimenttosavedmetric_set__saved_metric")
    settings = ExperimentCalculationSettings.from_experiment(experiment, team_config=team_config)
    rank = metric_display_rank(experiment.secondary_metrics_ordered_uuids)
    calculation_configs = sorted(
        (
            settings.build_metric_config(metric_id=metric.uuid, role=metric.role, definition=metric.definition)
            for metric in get_metrics_for_calculation(experiment)
            if metric.role == "secondary"
        ),
        key=lambda config: rank(config.metric_id),
    )
    store = MetricResultStore(experiment_id=experiment.id)
    stats = settings.stats
    return SecondaryMetrics(
        metrics=tuple(
            _secondary_metric(experiment, config, store.current_stored_response(config))
            for config in calculation_configs
        ),
        method=settings.stats_method,
        confidence_level=stats.ci_level if isinstance(stats, BayesianSettings) else 1 - stats.alpha,
    )


def _secondary_metric(
    experiment: Experiment, config: MetricCalculationConfig, stored: StoredResponse | None
) -> SecondaryMetric:
    is_quantile = config.definition.get("metric_type") == "quantile"
    return SecondaryMetric(
        name=calculation_metric_name(experiment, config),
        result=MetricResultStats.from_response(stored.response, is_quantile=is_quantile)
        if stored is not None
        else None,
        result_from_earlier_settings=stored is not None
        and stored.configuration_status == ExperimentResultConfigurationStatus.PREVIOUS,
    )
