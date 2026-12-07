"""Helpers shared by the recalculation activity tests."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from unittest.mock import MagicMock, patch

from django.utils import timezone

from posthog.schema import PrecomputationMode

from posthog.models.team import Team
from posthog.models.user import User

from products.experiments.backend.models.experiment import Experiment, ExperimentMetricsRecalculation
from products.experiments.backend.temporal.models import RecalculationProgressUpdate
from products.experiments.backend.temporal.recalculation.calculation import (
    _calculate_experiment_metric_for_recalculation_sync,
)
from products.experiments.backend.temporal.recalculation.discovery import _discover_experiment_metrics_sync
from products.experiments.backend.temporal.recalculation.progress import _update_recalculation_progress_sync
from products.feature_flags.backend.models.feature_flag import FeatureFlag

_discover_raw = _discover_experiment_metrics_sync.func  # type: ignore[attr-defined]

_update_raw = _update_recalculation_progress_sync.func  # type: ignore[attr-defined]


def _discover(recalculation_id: str):
    with patch("products.experiments.backend.temporal.recalculation.discovery.close_old_connections"):
        return _discover_raw(recalculation_id)


def _update(update: RecalculationProgressUpdate):
    with patch("products.experiments.backend.temporal.recalculation.progress.close_old_connections"):
        return _update_raw(update)


def _calculate(
    experiment_id: int,
    metric_uuid: str,
    recalculation_id: str,
    query_to: str,
    role: str = "primary",
    is_final_attempt: bool = True,
    attempt: int = 1,
    precomputation_mode: PrecomputationMode | None = None,
    calculation_key_version: int = 1,
    task_queue: str = "",
):
    with patch("products.experiments.backend.temporal.recalculation.calculation.close_old_connections"):
        return _calculate_experiment_metric_for_recalculation_sync(
            experiment_id,
            metric_uuid,
            recalculation_id,
            query_to,
            role,
            is_final_attempt,
            attempt,
            precomputation_mode,
            calculation_key_version,
            task_queue,
        )


@contextmanager
def _patched_runner() -> Iterator[MagicMock]:
    with patch("products.experiments.backend.temporal.recalculation.calculation.ExperimentQueryRunner") as mock_runner:
        # A MagicMock in this attribute can't be stored in `metric_errors`.
        mock_runner.return_value.exposures_path = None
        # A MagicMock in this attribute reads as a direct scan, so the memo would record the mock's byte-limit errors.
        mock_runner.return_value.direct_scan = None
        yield mock_runner


_QUERY_TO = "2026-05-29T12:00:00+00:00"


class CalculationRowsMixin:
    team: Team
    user: User

    def _flag(self, key: str) -> FeatureFlag:
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key=key,
            name=f"Flag for {key}",
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "name": "Control", "rollout_percentage": 50},
                        {"key": "test", "name": "Test", "rollout_percentage": 50},
                    ]
                },
            },
        )

    def _experiment(self, flag_key: str, *, with_start_date: bool = True, metrics=None) -> Experiment:
        exp = Experiment.objects.create(
            team=self.team,
            created_by=self.user,
            feature_flag=self._flag(flag_key),
            name="exp",
            start_date=timezone.now() if with_start_date else None,
        )
        if metrics is not None:
            exp.metrics = metrics
            exp.save()
        return exp

    def _recalc(
        self,
        exp: Experiment,
        *,
        metric_uuids: list[str],
        total: int | None = None,
        query_to: datetime | None = None,
        trigger: str = ExperimentMetricsRecalculation.Trigger.MANUAL,
    ) -> ExperimentMetricsRecalculation:
        """Create a recalc row in the post-discovery + post-start state, so the calculate activity's
        input-validation guards (metric_uuids membership, query_to set) are satisfied as the workflow
        would have set them."""
        return ExperimentMetricsRecalculation.objects.create(
            team=self.team,
            experiment=exp,
            metric_uuids=metric_uuids,
            total_metrics=total if total is not None else len(metric_uuids),
            query_to=query_to or datetime.fromisoformat(_QUERY_TO),
            trigger=trigger,
        )


def _mean_metric(uuid: str) -> dict:
    # ExperimentMeanMetric requires a `source`; a bare {uuid, metric_type} dict fails pydantic validation.
    return {
        "uuid": uuid,
        "kind": "ExperimentMetric",
        "metric_type": "mean",
        "source": {"kind": "EventsNode", "event": "purchase"},
    }


@contextmanager
def _record_captures():
    """Patch the global posthoganalytics client so a test can assert the exact event
    name + properties without sending anything. Yields the list of captured capture(...) kwargs."""
    captured: list[dict] = []

    def _fake_capture(*args, **kwargs) -> None:
        captured.append(kwargs)

    with patch(
        "products.experiments.backend.temporal.recalculation.analytics.posthoganalytics.capture",
        _fake_capture,
    ):
        yield captured
