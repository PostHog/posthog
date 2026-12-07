from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from django.db import close_old_connections
from django.db.models import Exists, OuterRef, Q

import structlog
import temporalio.activity
from pydantic import ValidationError as PydanticValidationError
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    ExperimentFunnelMetric,
    ExperimentMeanMetric,
    ExperimentQuantileMetric,
    ExperimentQuery,
    ExperimentRatioMetric,
    ExperimentRetentionMetric,
)

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import tag_queries
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.sync import database_sync_to_async
from posthog.temporal.common.heartbeat_sync import HeartbeaterSync

from products.experiments.backend.facade.daily_calculation import daily_calculation_start_cutoff
from products.experiments.backend.facade.timeseries import (
    apply_saved_metric_overrides,
    backfill_experiment_timeseries,
    build_metric,
    daily_inline_metric_calculations,
    daily_saved_metric_calculations,
    is_daily_timeseries_metric,
    record_daily_metric_failure,
    record_daily_metric_result,
    saved_metric_link_for_calculation_key,
    sync_timeseries_recalculation,
)
from products.experiments.backend.hogql_queries.base_query_utils import experiment_window_end
from products.experiments.backend.hogql_queries.error_handling import (
    capture_experiment_metric_error_event,
    classify_experiment_query_error,
)
from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentQueryRunner
from products.experiments.backend.hogql_queries.utils import sanitize_non_finite
from products.experiments.backend.metric_calculation.byte_limited_scans import ByteLimitedScanMemo
from products.experiments.backend.models.experiment import Experiment, ExperimentToSavedMetric
from products.experiments.backend.temporal.timeseries.models import (
    TIMESERIES_METRIC_MAX_ATTEMPTS,
    ExperimentRegularMetricInput,
    ExperimentRegularMetricResult,
    ExperimentSavedMetricInput,
    ExperimentSavedMetricResult,
)
from products.experiments.backend.temporal.timeseries.utils import (
    check_significance_transition,
    recalculation_hour_filter,
)
from products.experiments.stats.shared.statistics import StatisticError

if TYPE_CHECKING:
    from products.experiments.backend.metric_calculation.config import MetricCalculationConfig

logger = structlog.get_logger(__name__)


def _build_metric_validated(
    metric_dict: dict[str, Any],
) -> (
    ExperimentMeanMetric
    | ExperimentFunnelMetric
    | ExperimentRatioMetric
    | ExperimentRetentionMetric
    | ExperimentQuantileMetric
):
    """A malformed stored metric dict is a config error, not a transient failure: convert the
    pydantic construction error to the DRF type classify_experiment_query_error marks permanent."""
    try:
        return build_metric(metric_dict)
    except PydanticValidationError as e:
        raise ValidationError(str(e)) from e


def _queued_calculation_config(
    query_runner: ExperimentQueryRunner, *, metric_uuid: str, definition: dict[str, Any], calculation_key: str
) -> "MetricCalculationConfig | None":
    """The config that the runner computes, in the key version of the queued key, or None when the runner's settings
    no longer give that key.

    The runner reads the experiment and the team settings when it is built, after the discovery computed the key. The
    stored definition builds the config, as in the discovery: the runner's own config reads the definition through the
    metric model, which adds null fields and so gives another key.
    """
    runtime_config = query_runner.calculation_config.settings.build_metric_config(
        metric_id=metric_uuid, role="primary", definition=definition
    )
    key_version = runtime_config.key_version_of(calculation_key)
    return runtime_config.with_key_version(key_version) if key_version is not None else None


def _log_settings_drift(experiment_id: int, metric_uuid: str) -> None:
    logger.info(
        "Skipping experiment metric calculation, because the settings changed after discovery",
        experiment_id=experiment_id,
        metric_uuid=metric_uuid,
    )


_SETTINGS_DRIFT_MESSAGE = "The calculation settings changed after the run was scheduled"


@database_sync_to_async
def _get_experiment_regular_metrics_for_hour_sync(hour: int) -> list[ExperimentRegularMetricInput]:
    close_old_connections()

    team_id_by_experiment_id = dict(
        Experiment.objects.not_deleted()
        .filter(
            recalculation_hour_filter(hour),
            status=Experiment.Status.RUNNING,
            start_date__gte=daily_calculation_start_cutoff(datetime.now(ZoneInfo("UTC"))),
        )
        .exclude(
            Q(metrics__isnull=True) | Q(metrics=[]),
            Q(metrics_secondary__isnull=True) | Q(metrics_secondary=[]),
        )
        .values_list("id", "team_id")
    )
    experiment_metrics = [
        ExperimentRegularMetricInput(
            experiment_id=calculation.experiment_id,
            metric_uuid=calculation.metric_uuid,
            fingerprint=calculation.calculation_key,
            team_id=calculation.team_id,
        )
        for calculation in daily_inline_metric_calculations(team_id_by_experiment_id)
    ]

    logger.info(
        "Discovered experiment metrics for hour",
        hour=hour,
        count=len(experiment_metrics),
    )

    return experiment_metrics


@temporalio.activity.defn
async def get_experiment_regular_metrics_for_hour(hour: int) -> list[ExperimentRegularMetricInput]:
    """Discover experiment-metrics that need calculation for teams scheduled at this hour."""
    return await _get_experiment_regular_metrics_for_hour_sync(hour)


@database_sync_to_async
def _calculate_experiment_regular_metric_sync(
    experiment_id: int,
    metric_uuid: str,
    fingerprint: str,
    attempt: int = 1,
) -> ExperimentRegularMetricResult:
    close_old_connections()

    logger.info(
        "Calculating experiment metric",
        experiment_id=experiment_id,
        metric_uuid=metric_uuid,
        fingerprint=fingerprint,
    )

    try:
        experiment = Experiment.objects.not_deleted().get(id=experiment_id)
    except Experiment.DoesNotExist:
        return ExperimentRegularMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Experiment {experiment_id} not found or deleted",
        )

    all_metrics = (experiment.metrics or []) + (experiment.metrics_secondary or [])
    metric_dict = None
    for metric in all_metrics:
        if metric.get("uuid") == metric_uuid:
            metric_dict = metric
            break

    if not metric_dict:
        return ExperimentRegularMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Metric {metric_uuid} not found in experiment {experiment_id}",
        )

    metric_type = metric_dict.get("metric_type")
    if not is_daily_timeseries_metric(metric_dict):
        return ExperimentRegularMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Unknown metric type: {metric_type}",
        )

    if not experiment.start_date:
        return ExperimentRegularMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Experiment {experiment_id} has no start_date",
        )

    query_from_utc = experiment.start_date
    now_utc = datetime.now(ZoneInfo("UTC"))
    query_to_utc = experiment_window_end(experiment, now_utc)

    display_key: str | None = None
    scan_memo = ByteLimitedScanMemo(team_id=experiment.team_id, experiment_id=experiment_id)
    byte_limit_lowered_before_run = scan_memo.byte_limit_lowered()
    query_runner: ExperimentQueryRunner | None = None
    calculation_config: MetricCalculationConfig | None = None
    try:
        # Inside the try so a malformed stored metric dict follows the same
        # failure path as a query error instead of escaping the activity.
        metric_obj = _build_metric_validated(metric_dict)
        experiment_query = ExperimentQuery(
            experiment_id=experiment_id,
            metric=metric_obj,
        )

        query_runner = ExperimentQueryRunner(
            query=experiment_query,
            team=experiment.team,
            as_of=query_to_utc,
            workload=Workload.OFFLINE,
            # Userless background recompute. Warehouse access is enforced when the metric is authored, so
            # resolve warehouse tables here instead of failing closed.
            bypass_warehouse_access_control=True,
            # Internal caller: keep exceptions raw so the except branches below see original types
            # (StatisticError must not arrive pre-converted to ValidationError). Also silences the
            # runner-level error event — this activity emits its own, on the final attempt.
            user_facing=False,
        )
        # .run() writes to the response cache. The "warming/*" trigger tells
        # run() this is a scheduled job, not a user query, so it skips logging
        # the events as "used by this team."
        calculation_config = _queued_calculation_config(
            query_runner, metric_uuid=metric_uuid, definition=metric_dict, calculation_key=fingerprint
        )
        if calculation_config is None:
            _log_settings_drift(experiment_id, metric_uuid)
            return ExperimentRegularMetricResult(
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                fingerprint=fingerprint,
                success=False,
                error_message=_SETTINGS_DRIFT_MESSAGE,
                skipped=True,
            )
        query_runner.byte_limited_scans = scan_memo.known_scans(calculation_config, window=query_to_utc)
        display_key = calculation_config.legacy_key()
        tag_queries(trigger="warming/experiment_timeseries")
        result = query_runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        scan_memo.forget(calculation_config, window=query_to_utc, scan=query_runner.direct_scan)
        result_dict = sanitize_non_finite(result.model_dump(mode="json"))

        record_daily_metric_result(
            experiment_id,
            metric_uuid=metric_uuid,
            calculation_key=fingerprint,
            window=query_to_utc,
            query_from=query_from_utc,
            result=result_dict,
            display_key=display_key,
        )

        check_significance_transition(
            experiment, metric_uuid, fingerprint, result_dict, query_to_utc, display_key=display_key
        )

        logger.info(
            "Successfully calculated experiment metric",
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
        )

        return ExperimentRegularMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=True,
        )

    except (StatisticError, ZeroDivisionError) as e:
        record_daily_metric_failure(
            experiment_id,
            metric_uuid=metric_uuid,
            calculation_key=fingerprint,
            window=query_to_utc,
            query_from=query_from_utc,
            error_message=str(e),
            display_key=display_key,
        )

        logger.warning(
            "Experiment metric calculation failed due to insufficient data",
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            error=str(e),
        )

        # Permanent failure, returned (not raised) — terminal on the first attempt.
        capture_experiment_metric_error_event(
            team=experiment.team,
            error=e,
            context="scheduled",
            mechanism="orchestrated",
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            metric_kind=metric_type,
            user=experiment.created_by,
        )

        return ExperimentRegularMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=str(e),
        )

    except Exception as e:
        if calculation_config is not None and query_runner is not None:
            scan_memo.record_failure(
                calculation_config,
                window=query_to_utc,
                scan=query_runner.direct_scan,
                error=e,
                byte_limit_lowered_before_run=byte_limit_lowered_before_run,
            )
        # A broken metric config fails deterministically: return it (not raise) so Temporal
        # doesn't retry and the worker interceptor doesn't report it to error tracking.
        is_permanent = classify_experiment_query_error(e) == "validation_error"

        record_daily_metric_failure(
            experiment_id,
            metric_uuid=metric_uuid,
            calculation_key=fingerprint,
            window=query_to_utc,
            query_from=query_from_utc,
            error_message=str(e),
            display_key=display_key,
        )

        if is_permanent:
            logger.warning(
                "Experiment metric calculation failed due to invalid metric configuration",
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                error=str(e),
            )
        else:
            logger.exception(
                "Experiment metric calculation failed",
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
            )

        # Temporal retries this activity; emit only on the terminal attempt so a transient
        # failure that recovers on a later attempt is never counted.
        if is_permanent or attempt >= TIMESERIES_METRIC_MAX_ATTEMPTS:
            capture_experiment_metric_error_event(
                team=experiment.team,
                error=e,
                context="scheduled",
                mechanism="orchestrated",
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                metric_kind=metric_type,
                user=experiment.created_by,
            )

        if is_permanent:
            return ExperimentRegularMetricResult(
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                fingerprint=fingerprint,
                success=False,
                error_message=str(e),
            )

        raise


@temporalio.activity.defn
async def calculate_experiment_regular_metric(
    experiment_id: int,
    metric_uuid: str,
    fingerprint: str,
) -> ExperimentRegularMetricResult:
    """Calculate timeseries results for a single experiment-metric combination."""
    return await _calculate_experiment_regular_metric_sync(
        experiment_id, metric_uuid, fingerprint, attempt=temporalio.activity.info().attempt
    )


@database_sync_to_async
def _get_experiment_saved_metrics_for_hour_sync(hour: int) -> list[ExperimentSavedMetricInput]:
    close_old_connections()

    team_id_by_experiment_id = dict(
        Experiment.objects.not_deleted()
        .filter(
            Exists(ExperimentToSavedMetric.objects.filter(experiment_id=OuterRef("id"))),
            recalculation_hour_filter(hour),
            status=Experiment.Status.RUNNING,
            start_date__gte=daily_calculation_start_cutoff(datetime.now(ZoneInfo("UTC"))),
        )
        .values_list("id", "team_id")
    )
    experiment_metrics = [
        ExperimentSavedMetricInput(
            experiment_id=calculation.experiment_id,
            metric_uuid=calculation.metric_uuid,
            fingerprint=calculation.calculation_key,
            team_id=calculation.team_id,
        )
        for calculation in daily_saved_metric_calculations(team_id_by_experiment_id)
    ]

    logger.info(
        "Discovered experiment saved metrics for hour",
        hour=hour,
        count=len(experiment_metrics),
    )

    return experiment_metrics


@temporalio.activity.defn
async def get_experiment_saved_metrics_for_hour(hour: int) -> list[ExperimentSavedMetricInput]:
    """Discover experiment-saved metrics that need calculation for teams scheduled at this hour."""
    return await _get_experiment_saved_metrics_for_hour_sync(hour)


@database_sync_to_async
def _calculate_experiment_saved_metric_sync(
    experiment_id: int,
    metric_uuid: str,
    fingerprint: str,
    attempt: int = 1,
) -> ExperimentSavedMetricResult:
    close_old_connections()

    logger.info(
        "Calculating experiment saved metric",
        experiment_id=experiment_id,
        metric_uuid=metric_uuid,
        fingerprint=fingerprint,
    )

    try:
        experiment = Experiment.objects.not_deleted().get(id=experiment_id)
    except Experiment.DoesNotExist:
        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Experiment {experiment_id} not found or deleted",
        )

    links = [
        link
        for link in experiment.experimenttosavedmetric_set.select_related("saved_metric").order_by("id")
        if link.saved_metric.query.get("uuid") == metric_uuid
    ]
    if not links:
        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Saved metric {metric_uuid} not found for experiment {experiment_id}",
        )

    # Each link that shares this uuid was queued under its own key.
    if len(links) == 1:
        link: ExperimentToSavedMetric | None = links[0]
    else:
        link_id = saved_metric_link_for_calculation_key(
            experiment_id, team_id=experiment.team_id, metric_uuid=metric_uuid, calculation_key=fingerprint
        )
        link = next((candidate for candidate in links if candidate.id == link_id), None)
    if link is None:
        _log_settings_drift(experiment_id, metric_uuid)
        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=_SETTINGS_DRIFT_MESSAGE,
            skipped=True,
        )

    # The frontend receives saved metrics with two extra fields injected before
    # they get posted back to /query: the link overrides (via resolveSharedMetric
    # in experiments/utils.ts, which mirrors apply_saved_metric_overrides) and
    # a fingerprint (added by the experiment API serializer). The activity must
    # apply both or the response cache key diverges from /query's.
    query = {
        **apply_saved_metric_overrides(link.saved_metric.query, link.metadata or {}),
        "fingerprint": fingerprint,
    }
    metric_type = query.get("metric_type")
    if not is_daily_timeseries_metric(query):
        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Unknown metric type: {metric_type}",
        )

    if not experiment.start_date:
        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=f"Experiment {experiment_id} has no start_date",
        )

    query_from_utc = experiment.start_date
    now_utc = datetime.now(ZoneInfo("UTC"))
    query_to_utc = experiment_window_end(experiment, now_utc)

    display_key: str | None = None
    scan_memo = ByteLimitedScanMemo(team_id=experiment.team_id, experiment_id=experiment_id)
    byte_limit_lowered_before_run = scan_memo.byte_limit_lowered()
    query_runner: ExperimentQueryRunner | None = None
    calculation_config: MetricCalculationConfig | None = None
    try:
        # Inside the try so a malformed stored metric dict follows the same
        # failure path as a query error instead of escaping the activity.
        metric_obj = _build_metric_validated(query)
        experiment_query = ExperimentQuery(
            experiment_id=experiment_id,
            metric=metric_obj,
        )

        query_runner = ExperimentQueryRunner(
            query=experiment_query,
            team=experiment.team,
            as_of=query_to_utc,
            workload=Workload.OFFLINE,
            # Userless background recompute. Warehouse access is enforced when the metric is authored, so
            # resolve warehouse tables here instead of failing closed.
            bypass_warehouse_access_control=True,
            # Internal caller: keep exceptions raw so the except branches below see original types
            # (StatisticError must not arrive pre-converted to ValidationError). Also silences the
            # runner-level error event — this activity emits its own, on the final attempt.
            user_facing=False,
        )
        # .run() writes to the response cache. The "warming/*" trigger tells
        # run() this is a scheduled job, not a user query, so it skips logging
        # the events as "used by this team."
        calculation_config = _queued_calculation_config(
            query_runner, metric_uuid=metric_uuid, definition=query, calculation_key=fingerprint
        )
        if calculation_config is None:
            _log_settings_drift(experiment_id, metric_uuid)
            return ExperimentSavedMetricResult(
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                fingerprint=fingerprint,
                success=False,
                error_message=_SETTINGS_DRIFT_MESSAGE,
                skipped=True,
            )
        query_runner.byte_limited_scans = scan_memo.known_scans(calculation_config, window=query_to_utc)
        display_key = calculation_config.legacy_key()
        tag_queries(trigger="warming/experiment_timeseries")
        result = query_runner.run(execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS)
        scan_memo.forget(calculation_config, window=query_to_utc, scan=query_runner.direct_scan)
        result_dict = sanitize_non_finite(result.model_dump(mode="json"))

        record_daily_metric_result(
            experiment_id,
            metric_uuid=metric_uuid,
            calculation_key=fingerprint,
            window=query_to_utc,
            query_from=query_from_utc,
            result=result_dict,
            display_key=display_key,
        )

        check_significance_transition(
            experiment, metric_uuid, fingerprint, result_dict, query_to_utc, display_key=display_key
        )

        logger.info(
            "Successfully calculated experiment saved metric",
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
        )

        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=True,
        )

    except (StatisticError, ZeroDivisionError) as e:
        record_daily_metric_failure(
            experiment_id,
            metric_uuid=metric_uuid,
            calculation_key=fingerprint,
            window=query_to_utc,
            query_from=query_from_utc,
            error_message=str(e),
            display_key=display_key,
        )

        logger.warning(
            "Experiment saved metric calculation failed due to insufficient data",
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            error=str(e),
        )

        # Permanent failure, returned (not raised) — terminal on the first attempt.
        capture_experiment_metric_error_event(
            team=experiment.team,
            error=e,
            context="scheduled",
            mechanism="orchestrated",
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            metric_kind=metric_type,
            user=experiment.created_by,
        )

        return ExperimentSavedMetricResult(
            experiment_id=experiment_id,
            metric_uuid=metric_uuid,
            fingerprint=fingerprint,
            success=False,
            error_message=str(e),
        )

    except Exception as e:
        if calculation_config is not None and query_runner is not None:
            scan_memo.record_failure(
                calculation_config,
                window=query_to_utc,
                scan=query_runner.direct_scan,
                error=e,
                byte_limit_lowered_before_run=byte_limit_lowered_before_run,
            )
        # A broken metric config fails deterministically: return it (not raise) so Temporal
        # doesn't retry and the worker interceptor doesn't report it to error tracking.
        is_permanent = classify_experiment_query_error(e) == "validation_error"

        record_daily_metric_failure(
            experiment_id,
            metric_uuid=metric_uuid,
            calculation_key=fingerprint,
            window=query_to_utc,
            query_from=query_from_utc,
            error_message=str(e),
            display_key=display_key,
        )

        if is_permanent:
            logger.warning(
                "Experiment saved metric calculation failed due to invalid metric configuration",
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                error=str(e),
            )
        else:
            logger.exception(
                "Experiment saved metric calculation failed",
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
            )

        # Temporal retries this activity; emit only on the terminal attempt so a transient
        # failure that recovers on a later attempt is never counted.
        if is_permanent or attempt >= TIMESERIES_METRIC_MAX_ATTEMPTS:
            capture_experiment_metric_error_event(
                team=experiment.team,
                error=e,
                context="scheduled",
                mechanism="orchestrated",
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                metric_kind=metric_type,
                user=experiment.created_by,
            )

        if is_permanent:
            return ExperimentSavedMetricResult(
                experiment_id=experiment_id,
                metric_uuid=metric_uuid,
                fingerprint=fingerprint,
                success=False,
                error_message=str(e),
            )

        raise


@temporalio.activity.defn
async def calculate_experiment_saved_metric(
    experiment_id: int,
    metric_uuid: str,
    fingerprint: str,
) -> ExperimentSavedMetricResult:
    """Calculate timeseries results for a single experiment-saved metric combination."""
    return await _calculate_experiment_saved_metric_sync(
        experiment_id, metric_uuid, fingerprint, attempt=temporalio.activity.info().attempt
    )


@database_sync_to_async
def _create_recalculation_from_timeseries_sync(experiment_id: int, team_id: int, run_started_at: str) -> str | None:
    close_old_connections()
    return sync_timeseries_recalculation(
        experiment_id, team_id=team_id, run_started_at=datetime.fromisoformat(run_started_at)
    )


@temporalio.activity.defn
async def create_recalculation_from_timeseries(experiment_id: int, team_id: int, run_started_at: str) -> str | None:
    """Assemble a completed metrics recalculation from the timeseries points this run wrote for one experiment."""
    return await _create_recalculation_from_timeseries_sync(experiment_id, team_id, run_started_at)


@temporalio.activity.defn
def backfill_experiment_metric(recalculation_id: str) -> dict[str, Any]:
    """Backfill timeseries data for an experiment recalculation request."""
    close_old_connections()
    with HeartbeaterSync(logger=logger):
        return backfill_experiment_timeseries(recalculation_id)
