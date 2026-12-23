from typing import Any

import numpy as np

from posthog.schema import DetectorType

from posthog.tasks.alerts.detectors.base import BaseDetector, DetectionResult, DetectorArtifact
from posthog.tasks.alerts.detectors.normalizers import UNIFY, FitError
from posthog.tasks.alerts.detectors.registry import register_detector


def _iqr_fence_distances(
    window_data: np.ndarray, lower_fence: float, upper_fence: float, iqr: float | np.floating
) -> np.ndarray:
    """Compute IQR fence distances for all points in a window."""
    return np.where(
        window_data < lower_fence,
        (lower_fence - window_data) / iqr if iqr > 0 else 0.0,
        np.where(window_data > upper_fence, (window_data - upper_fence) / iqr if iqr > 0 else 0.0, 0.0),
    )


def _iqr_fence_distance(
    value: float | np.floating, lower_fence: float, upper_fence: float, iqr: float | np.floating, constant: bool
) -> float:
    """The fence distance of one point.

    A constant window has no IQR to measure a distance in, so any other value gets a distance of one, above the
    zeros that the training points get.
    """
    if constant:
        return 1.0 if value < lower_fence or value > upper_fence else 0.0
    if iqr == 0:
        return 0.0
    if value < lower_fence:
        return float((lower_fence - value) / iqr)
    if value > upper_fence:
        return float((value - upper_fence) / iqr)
    return 0.0


@register_detector(DetectorType.IQR)
class IQRDetector(BaseDetector):
    """
    Interquartile Range (IQR) based anomaly detection.

    Classic outlier detection using Tukey's fences:
    - Values below Q1 - multiplier*IQR are anomalies
    - Values above Q3 + multiplier*IQR are anomalies

    The raw score is the distance from the nearest fence, in IQRs. The
    normalizer maps it to [0, 1] against the distances of the training window,
    with pyod's ``unify`` method by default (standardize, then erf).

    Config:
        threshold: float - Anomaly probability threshold (default: 0.95)
        multiplier: float - IQR multiplier for fences (default: 1.5)
        window: int - Rolling window size (default: 30)
    """

    DEFAULT_MULTIPLIER = 1.5
    DEFAULT_NORMALIZER = UNIFY

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        # An explicit 0 is valid, so only a missing or None multiplier takes the default.
        multiplier = config.get("multiplier")
        self.multiplier: float = self.DEFAULT_MULTIPLIER if multiplier is None else multiplier

    def detect(self, data: np.ndarray) -> DetectionResult:
        threshold = self.threshold
        multiplier = self.multiplier
        window = self.window
        # preprocess() only ever runs a single first-difference pass when diffs_n is truthy
        # (it's a boolean toggle, not a pass count), so exactly one synthetic leading point
        # is introduced regardless of the configured magnitude.
        diffs_n = 1 if self.preprocessing_config.get("diffs_n") else 0
        offset = max(self.training_offset, 1)

        if not self._validate_data(data, min_length=window + offset + diffs_n):
            return DetectionResult(is_anomaly=False)

        original_length = len(data)
        data = self.preprocess(data)
        values = data if data.ndim == 1 else data[:, 0]
        # Differencing prepends synthetic (zero-valued) points to keep the array
        # length unchanged - drop them so the training window only ever sees
        # genuine differenced values.
        values = values[diffs_n:]

        # Honor training_offset to exclude points closest to the one being
        # scored, so a live check agrees with detect_batch().
        window_data = values[-(window + offset) : -offset]
        q1 = np.percentile(window_data, 25)
        q3 = np.percentile(window_data, 75)
        iqr = q3 - q1

        lower_fence = q1 - multiplier * iqr
        upper_fence = q3 + multiplier * iqr

        current_value = values[-1]

        raw_distance = _iqr_fence_distance(
            current_value, lower_fence, upper_fence, iqr, constant=bool(np.ptp(window_data) == 0)
        )

        try:
            fitted = self._fit_normalizer(_iqr_fence_distances(window_data, lower_fence, upper_fence, iqr))
        except FitError:
            return DetectionResult(is_anomaly=False)

        prob = self._normalize(fitted, raw_distance)
        is_anomaly = prob > threshold

        return DetectionResult(
            is_anomaly=is_anomaly,
            score=prob,
            triggered_indices=[original_length - 1] if is_anomaly else [],
            all_scores=[prob],
            metadata={
                "q1": float(q1),
                "q3": float(q3),
                "iqr": float(iqr),
                "lower_fence": float(lower_fence),
                "upper_fence": float(upper_fence),
                "value": float(current_value),
                "raw_distance": raw_distance,
                "normalizer": fitted["method"],
            },
        )

    def detect_batch(self, data: np.ndarray) -> DetectionResult:
        threshold = self.threshold
        multiplier = self.multiplier
        window = self.window
        # preprocess() only ever runs a single first-difference pass when diffs_n is truthy
        # (it's a boolean toggle, not a pass count), so exactly one synthetic leading point
        # is introduced regardless of the configured magnitude.
        diffs_n = 1 if self.preprocessing_config.get("diffs_n") else 0
        offset = max(self.training_offset, 1)

        if not self._validate_data(data, min_length=window + offset + diffs_n):
            return DetectionResult(is_anomaly=False)

        data = self.preprocess(data)
        values = data if data.ndim == 1 else data[:, 0]
        # Keep indices aligned with the original series: scores/triggers below
        # are shifted back by diffs_n before being returned.
        values = values[diffs_n:]

        triggered = []
        scores: list[float | None] = [None] * (diffs_n + window + offset - 1)

        for i in range(window + offset - 1, len(values)):
            window_data = values[i - window - offset + 1 : i - offset + 1]
            q1 = np.percentile(window_data, 25)
            q3 = np.percentile(window_data, 75)
            iqr = q3 - q1

            lower_fence = q1 - multiplier * iqr
            upper_fence = q3 + multiplier * iqr

            raw_distance = _iqr_fence_distance(
                values[i], lower_fence, upper_fence, iqr, constant=bool(np.ptp(window_data) == 0)
            )

            try:
                fitted = self._fit_normalizer(_iqr_fence_distances(window_data, lower_fence, upper_fence, iqr))
            except FitError:
                scores.append(None)
                continue

            prob = self._normalize(fitted, raw_distance)
            scores.append(prob)
            if prob > threshold:
                triggered.append(i + diffs_n)

        return DetectionResult(
            is_anomaly=len(triggered) > 0,
            score=scores[-1] if scores else None,
            triggered_indices=triggered,
            all_scores=scores,
        )

    def fit(self, history: np.ndarray) -> DetectorArtifact:
        multiplier = self.multiplier
        window = self.window
        diffs_n = 1 if self.preprocessing_config.get("diffs_n") else 0
        rows = self._fit_rows(history, min_rows=window + diffs_n)
        values = rows if rows.ndim == 1 else rows[:, 0]
        window_data = values[diffs_n:][-window:]
        q1 = np.percentile(window_data, 25)
        q3 = np.percentile(window_data, 75)
        iqr = q3 - q1
        lower_fence = q1 - multiplier * iqr
        upper_fence = q3 + multiplier * iqr
        return self._artifact(
            {
                "q1": float(q1),
                "q3": float(q3),
                "iqr": float(iqr),
                "lower_fence": float(lower_fence),
                "upper_fence": float(upper_fence),
                "constant": bool(np.ptp(window_data) == 0),
                "normalizer": self._fit_normalizer(_iqr_fence_distances(window_data, lower_fence, upper_fence, iqr)),
            }
        )

    def _score_rows(
        self, artifact: DetectorArtifact, rows: np.ndarray
    ) -> tuple[list[float | None], list[dict[str, Any]]]:
        params = artifact.params
        iqr = params["iqr"]
        lower_fence = params["lower_fence"]
        upper_fence = params["upper_fence"]
        fitted = params["normalizer"]
        scores: list[float | None] = []
        metadata: list[dict[str, Any]] = []
        for value in rows if rows.ndim == 1 else rows[:, 0]:
            raw_distance = _iqr_fence_distance(value, lower_fence, upper_fence, iqr, constant=params["constant"])
            scores.append(self._normalize(fitted, raw_distance))
            metadata.append(
                {
                    "q1": params["q1"],
                    "q3": params["q3"],
                    "iqr": iqr,
                    "lower_fence": lower_fence,
                    "upper_fence": upper_fence,
                    "value": float(value),
                    "raw_distance": raw_distance,
                    "normalizer": fitted["method"],
                }
            )
        return scores, metadata

    @classmethod
    def get_default_config(cls) -> dict[str, Any]:
        return {
            "type": DetectorType.IQR.value,
            "threshold": cls.DEFAULT_THRESHOLD,
            "multiplier": cls.DEFAULT_MULTIPLIER,
            "window": 30,
        }
