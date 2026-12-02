from datetime import UTC, date, datetime, timedelta

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.utils import timezone as django_timezone

import numpy as np
from parameterized import parameterized

from posthog.models.user import User

from products.autoresearch.backend.dataset.labeling import PREDICTION_EVENT_NAME, SHADOW_MODEL_ROLE
from products.autoresearch.backend.evaluation import online_validation
from products.autoresearch.backend.evaluation.maturity import OUTCOME_INGESTION_GRACE
from products.autoresearch.backend.evaluation.online_validation import (
    STALE_RUN_AFTER,
    OnlineValidationError,
    _auc_confidence_interval,
    _compute_validation_metrics,
    _expected_calibration_error,
    _lift_at_k,
    _quantile_calibration_bins,
    _update_model_realized_metrics,
    find_pending_validation_dates,
    run_online_validation_for_pipeline,
)
from products.autoresearch.backend.evaluation.segment_thresholds import (
    FIXED_LIKELY_THRESHOLD,
    champion_score_calibration,
    segment_thresholds,
    training_base_rate,
)
from products.autoresearch.backend.models import AutoresearchModel, AutoresearchPipeline, AutoresearchRun
from products.autoresearch.backend.query import BATCH_QUERY, HogQLResult
from products.autoresearch.backend.testing import TeamScopedTestMixin

FROZEN_NOW = "2026-09-11T12:00:00Z"


class TestComputeValidationMetrics(SimpleTestCase):
    def _predictions(self) -> dict[str, float]:
        return {"user-1": 0.9, "user-2": 0.8, "user-3": 0.4, "user-4": 0.3, "user-5": 0.1}

    def test_returns_base_counts(self):
        metrics = _compute_validation_metrics(
            self._predictions(),
            frozenset(["user-1", "user-2"]),
            prediction_date=date(2026, 9, 6),
            likely_threshold=FIXED_LIKELY_THRESHOLD,
        )
        assert metrics["n_scored"] == 5
        assert metrics["n_positive"] == 2
        assert metrics["n_negative"] == 3
        assert metrics["base_rate"] == 0.4
        assert metrics["mean_p_y"] == 0.5
        assert metrics["weekday"] == 7
        assert metrics["realized_auc_ci_low"] <= metrics["realized_auc"] <= metrics["realized_auc_ci_high"]
        assert sum(b["n"] for b in metrics["calibration_bins"]) == 5
        assert 0.0 <= metrics["brier_score"] <= 1.0
        assert 0.0 <= metrics["calibration_error"] <= 1.0
        assert metrics["lift_at_10"] > 0.0

    @parameterized.expand(
        [
            ("perfect_separation", {"high-1": 0.95, "high-2": 0.90, "low-1": 0.05, "low-2": 0.10}, 1.0),
            ("reversed_scores", {"high-1": 0.05, "high-2": 0.10, "low-1": 0.95, "low-2": 0.90}, 0.0),
        ]
    )
    def test_realized_auc(self, _name, preds, expected_auc):
        metrics = _compute_validation_metrics(
            preds,
            frozenset(["high-1", "high-2"]),
            prediction_date=date(2026, 9, 1),
            likely_threshold=FIXED_LIKELY_THRESHOLD,
        )
        assert metrics["realized_auc"] == expected_auc

    @parameterized.expand(
        [
            ("no_positives", frozenset()),
            ("no_negatives", frozenset(["user-1", "user-2"])),
        ]
    )
    def test_single_class_skips_only_the_auc(self, _name, labels):
        metrics = _compute_validation_metrics(
            {"user-1": 0.5, "user-2": 0.6},
            labels,
            prediction_date=date(2026, 9, 1),
            likely_threshold=FIXED_LIKELY_THRESHOLD,
        )
        assert metrics["warning"] == "single_class_no_auc"
        assert "realized_auc" not in metrics
        assert "realized_auc_ci_low" not in metrics
        assert "realized_auc_ci_high" not in metrics
        assert metrics["mean_p_y"] == 0.55
        assert sum(b["n"] for b in metrics["calibration_bins"]) == 2
        assert 0.0 <= metrics["brier_score"] <= 1.0
        assert 0.0 <= metrics["calibration_error"] <= 1.0
        assert "lift_at_10" in metrics
        for counts in metrics["confusion"].values():
            assert counts["tp"] + counts["fp"] + counts["fn"] + counts["tn"] == 2
        if labels:
            assert metrics["average_precision"] == 1.0
            assert metrics["confusion"]["likely"]["recall"] == 0.5
        else:
            assert metrics["average_precision"] is None
            assert metrics["confusion"]["likely"] == {
                "tp": 0,
                "fp": 1,
                "fn": 0,
                "tn": 1,
                "n_flagged": 1,
                "precision": 0.0,
                "recall": None,
            }

    def test_confusion_counts_flag_every_tie_at_the_top_k_boundary(self):
        scores = [0.9, 0.7, 0.7, 0.7, 0.5, 0.3, 0.2, 0.1, 0.1, 0.05]
        preds = {f"user-{i}": score for i, score in enumerate(scores)}
        positives = frozenset(["user-0", "user-3", "user-5"])

        metrics = _compute_validation_metrics(
            preds, positives, prediction_date=date(2026, 9, 1), likely_threshold=FIXED_LIKELY_THRESHOLD
        )
        reversed_metrics = _compute_validation_metrics(
            dict(reversed(list(preds.items()))),
            positives,
            prediction_date=date(2026, 9, 1),
            likely_threshold=FIXED_LIKELY_THRESHOLD,
        )

        assert metrics["confusion"] == reversed_metrics["confusion"]
        assert metrics["confusion"]["top_10"] == {
            "tp": 1,
            "fp": 0,
            "fn": 2,
            "tn": 7,
            "n_flagged": 1,
            "precision": 1.0,
            "recall": 0.3333,
        }
        assert metrics["confusion"]["top_20"] == {
            "tp": 2,
            "fp": 2,
            "fn": 1,
            "tn": 5,
            "n_flagged": 4,
            "precision": 0.5,
            "recall": 0.6667,
        }
        assert metrics["confusion"]["likely"] == metrics["confusion"]["top_20"]
        for counts in metrics["confusion"].values():
            assert counts["tp"] + counts["fp"] + counts["fn"] + counts["tn"] == metrics["n_scored"]
            assert counts["tp"] + counts["fn"] == metrics["n_positive"]
        assert 0.0 < metrics["average_precision"] <= 1.0


def _checked_date(*entries: tuple[str, str, int, int, float | None]) -> AutoresearchRun:
    return AutoresearchRun(
        metrics={
            "per_model": {
                model_id: {"emitted_role": role, "n_scored": n_scored, "n_positive": n_positive, "mean_p_y": mean_p_y}
                for model_id, role, n_scored, n_positive, mean_p_y in entries
            }
        }
    )


class TestSegmentThresholds(SimpleTestCase):
    @parameterized.expand(
        [
            ("rare_target", [[("m", "champion", 2000, 30, None)]], (0.045, 0.015, 0.015)),
            (
                "pooled_over_dates",
                [[("m", "champion", 1000, 10, None)], [("m", "champion", 1000, 30, None)]],
                (0.06, 0.02, 0.02),
            ),
            ("high_base_rate_is_capped", [[("m", "champion", 100, 50, None)]], (0.75, 0.5, 0.5)),
            (
                "shadow_models_are_skipped",
                [[("m", "champion", 1000, 20, None), ("s", "shadow", 1000, 900, None)]],
                (0.06, 0.02, 0.02),
            ),
            ("too_few_positives_is_fixed", [[("m", "champion", 1000, 5, None)]], (0.6, 0.2, None)),
            ("no_checked_dates_is_fixed", [], (0.6, 0.2, None)),
        ]
    )
    def test_cut_points_follow_the_realized_base_rate(self, _name, dates, expected):
        thresholds = segment_thresholds([_checked_date(*entries) for entries in dates])

        assert (thresholds.likely, thresholds.possible, thresholds.base_rate) == expected
        assert thresholds.dates == len(dates)

    @parameterized.expand(
        [
            ("no_checked_dates_uses_training", [], 0.004, (0.012, 0.004, 0.004, "training")),
            (
                "too_few_realized_positives_uses_training",
                [[("m", "champion", 1000, 5, None)]],
                0.004,
                (0.012, 0.004, 0.004, "training"),
            ),
            (
                "realized_rate_wins_over_training",
                [[("m", "champion", 2000, 30, None)]],
                0.004,
                (0.045, 0.015, 0.015, "realized"),
            ),
            ("no_training_rate_is_fixed", [], None, (0.6, 0.2, None, "fixed")),
        ]
    )
    def test_training_rate_applies_until_the_realized_rate_is_stable(self, _name, dates, training_rate, expected):
        thresholds = segment_thresholds([_checked_date(*entries) for entries in dates], training_rate=training_rate)

        assert (thresholds.likely, thresholds.possible, thresholds.base_rate, thresholds.source) == expected

    @parameterized.expand(
        [
            ("recorded_counts", {"training_population": 50_000, "training_positives": 200}, 0.004),
            ("fit_before_counts_were_recorded", {"holdout_auc": 0.7}, None),
            ("too_few_positives", {"training_population": 50_000, "training_positives": 9}, None),
            ("no_metrics", None, None),
        ]
    )
    def test_training_base_rate(self, _name, metrics, expected):
        assert training_base_rate(metrics) == expected

    @parameterized.expand(
        [
            ("calibrated", 0.025, False),
            ("class_weighted", 0.3, True),
            ("under_predicting", 0.005, True),
        ]
    )
    def test_champion_score_calibration(self, _name, mean_p_y, expect_miscalibrated):
        runs = [
            _checked_date(("champ", "champion", 1000, 20, mean_p_y)),
            _checked_date(("former", "champion", 1000, 20, 0.9)),
        ]

        calibration = champion_score_calibration(runs, "champ")

        assert calibration is not None
        assert (calibration.mean_p_y, calibration.base_rate) == (mean_p_y, 0.02)
        assert calibration.miscalibrated is expect_miscalibrated


class TestAucConfidenceInterval(SimpleTestCase):
    def test_interval_narrows_as_the_classes_grow(self):
        few = _auc_confidence_interval(0.75, n_pos=20, n_neg=200)
        many = _auc_confidence_interval(0.75, n_pos=2000, n_neg=20000)
        assert few.low < many.low < 0.75 < many.high < few.high
        # Hanley-McNeil standard error for these counts is about 0.065.
        assert abs((few.high - few.low) / 2 - 1.96 * 0.065) < 0.002

    def test_interval_is_clipped_to_one(self):
        interval = _auc_confidence_interval(0.99, n_pos=3, n_neg=3)
        assert 0.0 <= interval.low < 0.99
        assert interval.high == 1.0


class TestQuantileCalibrationBins(SimpleTestCase):
    def test_rare_target_scores_spread_over_ten_equal_bins(self):
        # Every score is below 0.1, so equal-width bins would put all users in one bin.
        y_score = np.linspace(0.001, 0.05, 100)
        y_true = np.zeros(100, dtype=np.int32)
        y_true[-5:] = 1
        bins = _quantile_calibration_bins(y_true, y_score)
        assert [b["n"] for b in bins] == [10] * 10
        assert [b["mean_p_y"] for b in bins] == sorted(b["mean_p_y"] for b in bins)
        assert bins[-1]["positive_rate"] == 0.5
        assert all(b["positive_rate"] == 0.0 for b in bins[:-1])

    @parameterized.expand(
        [
            ("all_scores_equal", [0.2] * 6, [6]),
            ("ties_never_split", [0.1] * 5 + [0.9] * 5, [5, 5]),
            ("tie_group_past_the_median_keeps_its_own_bin", [0.1] * 51 + [0.9] * 49, [51, 49]),
        ]
    )
    def test_equal_scores_share_a_bin(self, _name, scores, expected_counts):
        y_score = np.array(scores)
        bins = _quantile_calibration_bins(np.zeros(len(scores), dtype=np.int32), y_score)
        assert [b["n"] for b in bins] == expected_counts


class TestExpectedCalibrationError(SimpleTestCase):
    def test_perfect_calibration_zero_ece(self):
        ece = _expected_calibration_error(np.array([1, 0, 1, 0]), np.array([0.5, 0.5, 0.5, 0.5]))
        assert abs(ece) < 1e-6

    def test_overconfident_model_high_ece(self):
        ece = _expected_calibration_error(np.array([0, 0, 0, 0]), np.array([0.9, 0.9, 0.9, 0.9]))
        assert ece > 0.5


class TestLiftAtK(SimpleTestCase):
    def test_perfect_ranking_lift_at_50_is_2(self):
        lift = _lift_at_k(np.array([1, 1, 0, 0]), np.array([0.9, 0.8, 0.2, 0.1]), k=0.5)
        assert abs(lift - 2.0) < 1e-6

    def test_no_positives_returns_zero(self):
        assert _lift_at_k(np.array([0, 0, 0]), np.array([0.9, 0.5, 0.1]), k=0.5) == 0.0

    def test_lift_normalizes_by_the_rows_actually_selected(self):
        # 11 users at k=0.1 selects 2 rows (ceil), so the random baseline is 2/11 of the
        # positives, not 1.1.
        y_true = np.array([1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])
        y_score = np.array([0.99, 0.98, 0.5, 0.4, 0.3, 0.2, 0.1, 0.09, 0.08, 0.07, 0.06])
        assert abs(_lift_at_k(y_true, y_score, k=0.1) - 5.5) < 1e-6

    def test_ties_at_the_boundary_are_split_fractionally_whatever_the_row_order(self):
        y_true = np.array([1, 0, 0, 0, 1, 0])
        y_score = np.full(6, 0.5)
        assert abs(_lift_at_k(y_true, y_score, k=0.5) - 1.0) < 1e-6
        assert abs(_lift_at_k(y_true[::-1], y_score, k=0.5) - 1.0) < 1e-6


def _make_pipeline(team, user: User | None, horizon_days: int = 7) -> AutoresearchPipeline:
    return AutoresearchPipeline.objects.create(
        team=team,
        created_by=user,
        name="Test pipeline",
        target_event="$pageview",
        horizon_days=horizon_days,
        iteration_budget=50,
        iteration_budget_remaining=50,
    )


def _make_model(pipeline: AutoresearchPipeline) -> AutoresearchModel:
    return AutoresearchModel.objects.create(
        pipeline=pipeline,
        role=AutoresearchModel.Role.CHAMPION,
        model_recipe={"stub": True},
        recipe_hash="abc123",
        holdout_score=0.75,
    )


def _inference_run(
    pipeline: AutoresearchPipeline,
    model: AutoresearchModel | None,
    prediction_date: date,
    rows_scored: int,
    *,
    horizon_days: int = 7,
    status: str = AutoresearchRun.Status.COMPLETED,
) -> AutoresearchRun:
    return AutoresearchRun.objects.create(
        pipeline=pipeline,
        model=model,
        run_type=AutoresearchRun.RunType.INFERENCE,
        status=status,
        rows_scored=rows_scored,
        completed_at=django_timezone.now(),
        metrics={"prediction_date": prediction_date.isoformat(), "horizon_days": horizon_days},
    )


def _validation_run(
    pipeline: AutoresearchPipeline,
    prediction_date: date,
    status: str,
    *,
    started_at: datetime | None = None,
    horizon_days: int = 7,
    counts: dict[str, int] | None = None,
) -> AutoresearchRun:
    metrics: dict = {"prediction_date": prediction_date.isoformat(), "horizon_days": horizon_days}
    if counts is not None:
        metrics["per_model"] = {model_id: {"n_scored": n} for model_id, n in counts.items()}
    return AutoresearchRun.objects.create(
        pipeline=pipeline,
        run_type=AutoresearchRun.RunType.VALIDATION,
        status=status,
        started_at=started_at or django_timezone.now(),
        metrics=metrics,
    )


class TestUpdateModelRealizedMetrics(TeamScopedTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        self.model = _make_model(_make_pipeline(self.team, self.user))

    def test_clears_preliminary_on_first_validation(self):
        assert self.model.is_preliminary is True
        _update_model_realized_metrics(
            self.model, {"realized_auc": 0.82, "calibration_error": 0.05}, prediction_date=date(2026, 9, 1)
        )
        updated = AutoresearchModel.objects.get(pk=self.model.pk)
        assert updated.is_preliminary is False
        assert updated.realized_score == 0.82
        assert updated.calibration_error == 0.05
        assert updated.metrics["realized"]["prediction_date"] == "2026-09-01"

    @parameterized.expand(
        [
            ("newer_date_replaces", date(2026, 9, 2), 0.85),
            ("older_retry_keeps_the_newer_evidence", date(2026, 8, 30), 0.80),
        ]
    )
    def test_model_level_score_follows_the_newest_date(self, _name, second_date, expected_score):
        _update_model_realized_metrics(self.model, {"realized_auc": 0.80}, prediction_date=date(2026, 9, 1))
        _update_model_realized_metrics(self.model, {"realized_auc": 0.85}, prediction_date=second_date)
        self.model.refresh_from_db()
        assert self.model.realized_score == expected_score
        assert self.model.is_preliminary is False

    def test_no_auc_leaves_preliminary_unchanged(self):
        _update_model_realized_metrics(self.model, {"warning": "single_class_no_auc"}, prediction_date=date(2026, 9, 1))
        self.model.refresh_from_db()
        assert self.model.is_preliminary is True
        assert self.model.realized_score is None


@time_machine.travel(FROZEN_NOW, tick=False)
class TestFindPendingValidationDates(TeamScopedTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        self.pipeline = _make_pipeline(self.team, self.user)
        self.model = _make_model(self.pipeline)

    def test_matured_dates_come_from_the_inference_runs(self):
        matured = date(2026, 9, 1)
        _inference_run(self.pipeline, self.model, matured, rows_scored=5)
        _inference_run(self.pipeline, self.model, matured, rows_scored=8)
        # Not matured: 2026-09-05 + 7 days is after the frozen 2026-09-11.
        _inference_run(self.pipeline, self.model, date(2026, 9, 5), rows_scored=3)
        # Matured under the horizon the run recorded, not the pipeline's current 7 days.
        _inference_run(self.pipeline, self.model, date(2026, 9, 6), rows_scored=2, horizon_days=3)
        # Nothing emitted, and a run whose model was deleted: neither can be validated.
        _inference_run(self.pipeline, self.model, date(2026, 8, 20), rows_scored=0)
        _inference_run(self.pipeline, None, date(2026, 8, 21), rows_scored=4)

        pending = find_pending_validation_dates(self.pipeline)

        assert [(p.prediction_date, p.horizon_days, p.expected_rows_by_model) for p in pending] == [
            (matured, 7, {str(self.model.pk): 8}),
            (date(2026, 9, 6), 3, {str(self.model.pk): 2}),
        ]
        assert pending[0].window_start == datetime(2026, 9, 1, tzinfo=UTC)
        assert pending[0].window_end == datetime(2026, 9, 8, tzinfo=UTC)

    def test_maturity_waits_for_the_ingestion_grace(self):
        _inference_run(self.pipeline, self.model, date(2026, 9, 4), rows_scored=5)
        window_end = datetime(2026, 9, 11, tzinfo=UTC)
        with time_machine.travel(window_end + OUTCOME_INGESTION_GRACE - timedelta(minutes=1), tick=False):
            assert find_pending_validation_dates(self.pipeline) == []
        with time_machine.travel(window_end + OUTCOME_INGESTION_GRACE, tick=False):
            assert [p.prediction_date for p in find_pending_validation_dates(self.pipeline)] == [date(2026, 9, 4)]

    @parameterized.expand(
        [
            ("fresh_run_waits", timedelta(hours=1), False),
            ("abandoned_run_is_ignored", STALE_RUN_AFTER + timedelta(minutes=1), True),
        ]
    )
    def test_a_date_still_being_scored_waits(self, _name, age, expect_pending):
        matured = date(2026, 9, 1)
        _inference_run(self.pipeline, self.model, matured, rows_scored=5)
        in_flight = _inference_run(
            self.pipeline, self.model, matured, rows_scored=0, status=AutoresearchRun.Status.RUNNING
        )
        AutoresearchRun.objects.filter(pk=in_flight.pk).update(created_at=django_timezone.now() - age)

        assert [p.prediction_date for p in find_pending_validation_dates(self.pipeline)] == (
            [matured] if expect_pending else []
        )

    def test_models_scored_under_different_horizons_validate_as_separate_groups(self):
        # A 14-day replacement scored the same date as the 7-day champion: only the 7-day
        # window has closed by the frozen 2026-09-11, and each group carries its own models.
        other = AutoresearchModel.objects.create(
            pipeline=self.pipeline, role=AutoresearchModel.Role.CHALLENGER, model_recipe={"stub": True}, recipe_hash="x"
        )
        _inference_run(self.pipeline, self.model, date(2026, 9, 1), rows_scored=5, horizon_days=7)
        _inference_run(self.pipeline, other, date(2026, 9, 1), rows_scored=3, horizon_days=14)

        pending = find_pending_validation_dates(self.pipeline)

        assert [(p.horizon_days, p.expected_rows_by_model) for p in pending] == [(7, {str(self.model.pk): 5})]

    def test_a_deleted_model_does_not_reopen_a_validated_date(self):
        matured = date(2026, 9, 1)
        other = AutoresearchModel.objects.create(
            pipeline=self.pipeline, role=AutoresearchModel.Role.CHALLENGER, model_recipe={"stub": True}, recipe_hash="x"
        )
        _inference_run(self.pipeline, self.model, matured, rows_scored=5)
        _inference_run(self.pipeline, other, matured, rows_scored=3)
        _validation_run(
            self.pipeline, matured, AutoresearchRun.Status.COMPLETED, counts={str(self.model.pk): 5, str(other.pk): 3}
        )

        other.delete()

        assert find_pending_validation_dates(self.pipeline) == []

    def test_a_validated_date_becomes_pending_again_when_its_inference_runs_change(self):
        matured = date(2026, 9, 1)
        _inference_run(self.pipeline, self.model, matured, rows_scored=5)
        _validation_run(self.pipeline, matured, AutoresearchRun.Status.COMPLETED, counts={str(self.model.pk): 5})
        assert find_pending_validation_dates(self.pipeline) == []

        _inference_run(self.pipeline, self.model, matured, rows_scored=6)

        assert [p.expected_rows_by_model for p in find_pending_validation_dates(self.pipeline)] == [
            {str(self.model.pk): 6}
        ]

    @parameterized.expand(
        [
            ("completed_blocks", AutoresearchRun.Status.COMPLETED, timedelta(0), False),
            ("failed_is_retried", AutoresearchRun.Status.FAILED, timedelta(0), True),
            ("fresh_claim_blocks", AutoresearchRun.Status.RUNNING, timedelta(hours=1), False),
            ("stale_claim_is_retried", AutoresearchRun.Status.RUNNING, STALE_RUN_AFTER + timedelta(minutes=1), True),
        ]
    )
    def test_existing_validation_runs(self, _name, status, age, expect_pending):
        matured = date(2026, 9, 1)
        _inference_run(self.pipeline, self.model, matured, rows_scored=5)
        _validation_run(
            self.pipeline, matured, status, started_at=django_timezone.now() - age, counts={str(self.model.pk): 5}
        )

        pending = find_pending_validation_dates(self.pipeline)

        assert [p.prediction_date for p in pending] == ([matured] if expect_pending else [])


def _fake_hogql(
    *,
    predictions: list[list[object]],
    labels: list[list[object]],
    fail_labels_once: bool = False,
) -> MagicMock:
    """Answer the prediction query with ``predictions`` and the label query with ``labels``, recording each call."""
    state = {"labels_failed": False}

    def side_effect(*, team, query, user, execution_mode, query_context):
        if "argMax" in query.query:
            return HogQLResult(columns=["model_id", "person_id", "p_y", "emitted_role"], rows=predictions)
        if fail_labels_once and not state["labels_failed"]:
            state["labels_failed"] = True
            raise RuntimeError("clickhouse unavailable")
        return HogQLResult(columns=["person_id"], rows=labels)

    return MagicMock(side_effect=side_effect)


@time_machine.travel(FROZEN_NOW, tick=False)
class TestRunOnlineValidationForPipeline(TeamScopedTestMixin, BaseTest):
    def setUp(self):
        super().setUp()
        self.pipeline = _make_pipeline(self.team, self.user)
        self.champion = _make_model(self.pipeline)
        self.prediction_date = date(2026, 9, 1)
        _inference_run(self.pipeline, self.champion, self.prediction_date, rows_scored=4)

    def _prediction_rows(self, n: int) -> list[list[object]]:
        scores = [0.9, 0.8, 0.2, 0.1, 0.5]
        return [[str(self.champion.pk), f"user-{i}", scores[i], "champion"] for i in range(n)]

    def test_validates_a_matured_date_and_records_the_evidence(self):
        hogql = _fake_hogql(predictions=self._prediction_rows(4), labels=[["user-0"], ["user-1"]])

        with patch.object(online_validation, "run_hogql", hogql):
            runs = run_online_validation_for_pipeline(self.pipeline, query_context=BATCH_QUERY)

        assert [r.status for r in runs] == [AutoresearchRun.Status.COMPLETED]
        run = runs[0]
        assert run.rows_scored == 4
        assert run.metrics["prediction_date"] == "2026-09-01"
        assert run.metrics["realized_labels_count"] == 2
        per_model = run.metrics["per_model"][str(self.champion.pk)]
        assert per_model["emitted_role"] == "champion"
        assert per_model["model_role"] == "champion"
        assert per_model["realized_auc"] == 1.0
        assert per_model["weekday"] == 2
        self.champion.refresh_from_db()
        assert self.champion.realized_score == 1.0
        assert self.champion.is_preliminary is False
        assert self.champion.metrics["realized"]["prediction_date"] == "2026-09-01"
        assert find_pending_validation_dates(self.pipeline) == []

        prediction_call, label_call = hogql.call_args_list
        assert prediction_call.kwargs["query_context"] == label_call.kwargs["query_context"] == BATCH_QUERY
        assert prediction_call.kwargs["user"] == self.user
        assert prediction_call.kwargs["query"].values["limit"] == 5
        assert prediction_call.kwargs["query"].values["model_ids"] == (str(self.champion.pk),)
        assert prediction_call.kwargs["query"].values["horizon_days"] == "7"
        assert "$autoresearch_horizon_days'] = {horizon_days}" in prediction_call.kwargs["query"].query
        assert prediction_call.kwargs["query"].values["emitted_from"] == datetime(2026, 9, 1, tzinfo=UTC)
        assert label_call.kwargs["query"].values["window_start"] == datetime(2026, 9, 1, tzinfo=UTC)
        assert label_call.kwargs["query"].values["window_end"] == datetime(2026, 9, 8, tzinfo=UTC)
        assert label_call.kwargs["query"].values["limit"] == 5
        assert "LIMIT {limit}" in label_call.kwargs["query"].query

    @parameterized.expand(
        [
            ("no_earlier_dates_use_the_fixed_cut_point", [], FIXED_LIKELY_THRESHOLD),
            ("earlier_dates_set_it_by_lift", [(date(2026, 8, 31), 10)], 0.15),
            ("later_dates_are_ignored", [(date(2026, 8, 31), 10), (date(2026, 9, 2), 100)], 0.15),
        ]
    )
    def test_the_likely_counts_use_the_cut_point_from_earlier_dates(self, _name, checked, expected_threshold):
        for prediction_date, n_positive in checked:
            AutoresearchRun.objects.create(
                pipeline=self.pipeline,
                run_type=AutoresearchRun.RunType.VALIDATION,
                status=AutoresearchRun.Status.COMPLETED,
                completed_at=django_timezone.now(),
                metrics={
                    "prediction_date": prediction_date.isoformat(),
                    "horizon_days": 7,
                    "per_model": {
                        str(self.champion.pk): {"emitted_role": "champion", "n_scored": 200, "n_positive": n_positive}
                    },
                },
            )
        hogql = _fake_hogql(predictions=self._prediction_rows(4), labels=[["user-0"]])

        with patch.object(online_validation, "run_hogql", hogql):
            runs = run_online_validation_for_pipeline(self.pipeline)

        per_model = runs[0].metrics["per_model"][str(self.champion.pk)]
        assert per_model["likely_threshold"] == expected_threshold
        assert per_model["confusion"]["likely"]["n_flagged"] == sum(
            score >= expected_threshold for score in (0.9, 0.8, 0.2, 0.1)
        )

    @parameterized.expand(
        [
            ("fewer_rows_than_emitted", 3, "Found 3 of the 4 predictions"),
            ("more_rows_than_emitted", 5, "more rows than the inference runs account for (4)"),
        ]
    )
    def test_a_count_mismatch_fails_the_date_and_keeps_it_pending(self, _name, n_rows, error_fragment):
        hogql = _fake_hogql(predictions=self._prediction_rows(n_rows), labels=[["user-0"]])

        with patch.object(online_validation, "run_hogql", hogql):
            runs = run_online_validation_for_pipeline(self.pipeline)

        assert [r.status for r in runs] == [AutoresearchRun.Status.FAILED]
        assert error_fragment in runs[0].error
        assert "per_model" not in runs[0].metrics
        self.champion.refresh_from_db()
        assert self.champion.realized_score is None
        assert [p.prediction_date for p in find_pending_validation_dates(self.pipeline)] == [self.prediction_date]

    @parameterized.expand(
        [
            ("recent_run_waits_for_ingestion", timedelta(hours=1), 198, "ingestion may not have caught up"),
            ("old_run_with_a_large_loss_fails", timedelta(days=2), 197, "the missing events are lost, not late"),
            ("old_run_with_a_small_loss_validates", timedelta(days=2), 198, None),
        ]
    )
    def test_missing_predictions(self, _name, run_age, n_found, error_fragment):
        AutoresearchRun.objects.filter(pipeline=self.pipeline, run_type=AutoresearchRun.RunType.INFERENCE).update(
            rows_scored=200, completed_at=django_timezone.now() - run_age
        )
        rows = [[str(self.champion.pk), f"user-{i}", 0.9 if i < 5 else 0.1, "champion"] for i in range(n_found)]
        hogql = _fake_hogql(predictions=rows, labels=[[f"user-{i}"] for i in range(5)])

        with patch.object(online_validation, "run_hogql", hogql):
            runs = run_online_validation_for_pipeline(self.pipeline)

        if error_fragment is not None:
            assert [r.status for r in runs] == [AutoresearchRun.Status.FAILED]
            assert error_fragment in runs[0].error
            assert [p.prediction_date for p in find_pending_validation_dates(self.pipeline)] == [self.prediction_date]
            return
        assert [r.status for r in runs] == [AutoresearchRun.Status.COMPLETED]
        assert runs[0].rows_scored == 198
        per_model = runs[0].metrics["per_model"][str(self.champion.pk)]
        assert (per_model["n_scored"], per_model["n_expected"], per_model["n_missing"]) == (198, 200, 2)
        assert find_pending_validation_dates(self.pipeline) == []

    def test_a_query_failure_fails_that_date_and_continues_to_the_next(self):
        second_date = date(2026, 9, 2)
        _inference_run(self.pipeline, self.champion, second_date, rows_scored=4)
        hogql = _fake_hogql(predictions=self._prediction_rows(4), labels=[["user-0"]], fail_labels_once=True)

        with patch.object(online_validation, "run_hogql", hogql):
            runs = run_online_validation_for_pipeline(self.pipeline)

        assert [(r.metrics["prediction_date"], r.status) for r in runs] == [
            ("2026-09-01", AutoresearchRun.Status.FAILED),
            ("2026-09-02", AutoresearchRun.Status.COMPLETED),
        ]
        assert "Realized labels query failed" in runs[0].error

    @parameterized.expand(
        [
            ("deadline_passed", timedelta(0), ["2026-09-01"], [date(2026, 9, 2)]),
            ("deadline_ahead", timedelta(minutes=1), ["2026-09-01", "2026-09-02"], []),
        ]
    )
    def test_a_claim_deadline_leaves_the_rest_of_the_backlog_pending(
        self, _name, deadline_offset, validated, still_pending
    ):
        _inference_run(self.pipeline, self.champion, date(2026, 9, 2), rows_scored=4)
        hogql = _fake_hogql(predictions=self._prediction_rows(4), labels=[["user-0"]])

        with patch.object(online_validation, "run_hogql", hogql):
            runs = run_online_validation_for_pipeline(
                self.pipeline, claim_deadline=django_timezone.now() + deadline_offset
            )

        assert [(r.metrics["prediction_date"], r.status) for r in runs] == [
            (d, AutoresearchRun.Status.COMPLETED) for d in validated
        ]
        assert [p.prediction_date for p in find_pending_validation_dates(self.pipeline)] == still_pending

    @parameterized.expand(
        [
            ("completed", AutoresearchRun.Status.COMPLETED),
            ("still_running", AutoresearchRun.Status.RUNNING),
        ]
    )
    def test_an_inference_run_appearing_mid_validation_fails_the_date(self, _name, status):
        challenger = AutoresearchModel.objects.create(
            pipeline=self.pipeline,
            role=AutoresearchModel.Role.CHALLENGER,
            model_recipe={"stub": True},
            recipe_hash="def",
        )
        hogql = _fake_hogql(predictions=self._prediction_rows(4), labels=[["user-0"]])
        inner = hogql.side_effect

        def complete_a_rescore_then_answer(**kwargs):
            if "argMax" not in kwargs["query"].query:
                _inference_run(self.pipeline, challenger, self.prediction_date, rows_scored=4, status=status)
            return inner(**kwargs)

        with patch.object(online_validation, "run_hogql", MagicMock(side_effect=complete_a_rescore_then_answer)):
            runs = run_online_validation_for_pipeline(self.pipeline)

        assert [r.status for r in runs] == [AutoresearchRun.Status.FAILED]
        assert "changed while it was being validated" in runs[0].error
        self.champion.refresh_from_db()
        assert self.champion.realized_score is None
        if status == AutoresearchRun.Status.COMPLETED:
            pending = find_pending_validation_dates(self.pipeline)
            assert [set(p.expected_rows_by_model) for p in pending] == [{str(self.champion.pk), str(challenger.pk)}]

    def test_a_model_deleted_mid_validation_keeps_its_evidence_on_the_run(self):
        hogql = _fake_hogql(predictions=self._prediction_rows(4), labels=[["user-0"], ["user-1"]])
        inner = hogql.side_effect

        def delete_the_model_then_answer(**kwargs):
            if "argMax" not in kwargs["query"].query:
                AutoresearchModel.objects.filter(pk=self.champion.pk).delete()
            return inner(**kwargs)

        with patch.object(online_validation, "run_hogql", MagicMock(side_effect=delete_the_model_then_answer)):
            runs = run_online_validation_for_pipeline(self.pipeline)

        assert [r.status for r in runs] == [AutoresearchRun.Status.COMPLETED]
        per_model = runs[0].metrics["per_model"][str(self.champion.pk)]
        assert per_model["model_role"] == "deleted"
        assert per_model["realized_auc"] == 1.0
        assert find_pending_validation_dates(self.pipeline) == []

    def test_a_pipeline_without_a_creator_fails_before_any_query(self):
        self.pipeline.created_by = None
        self.pipeline.save(update_fields=["created_by"])
        hogql = _fake_hogql(predictions=[], labels=[])

        with patch.object(online_validation, "run_hogql", hogql), self.assertRaises(OnlineValidationError):
            run_online_validation_for_pipeline(self.pipeline)

        hogql.assert_not_called()
        assert not AutoresearchRun.objects.filter(run_type=AutoresearchRun.RunType.VALIDATION).exists()


@time_machine.travel(FROZEN_NOW, tick=False)
class TestPredictionFetchAgainstClickhouse(ClickhouseTestMixin, TeamScopedTestMixin, BaseTest):
    def test_a_group_larger_than_the_hogql_row_cap_validates_every_model(self):
        pipeline = _make_pipeline(self.team, self.user)
        champion = _make_model(pipeline)
        shadow = AutoresearchModel.objects.create(
            pipeline=pipeline, role=AutoresearchModel.Role.CHALLENGER, model_recipe={"stub": True}, recipe_hash="def"
        )
        persons = ["person-0", "person-1", "person-2"]
        for model, role in ((champion, "champion"), (shadow, SHADOW_MODEL_ROLE)):
            _inference_run(pipeline, model, date(2026, 9, 1), rows_scored=len(persons))
            for i, person_id in enumerate(persons):
                _create_event(
                    team=self.team,
                    event=PREDICTION_EVENT_NAME,
                    distinct_id=person_id,
                    timestamp=datetime(2026, 9, 1, 1, tzinfo=UTC),
                    properties={
                        "$autoresearch_pipeline_id": str(pipeline.pk),
                        "$autoresearch_model_id": str(model.pk),
                        "$autoresearch_model_role": role,
                        "$autoresearch_horizon_days": 7,
                        "$autoresearch_p_y": 0.2 * (i + 1),
                        "$autoresearch_prediction_date": "2026-09-01",
                        "$autoresearch_person_id": person_id,
                    },
                )

        # The two models emitted six predictions together, one more than the cap.
        with patch("posthog.hogql.constants.MAX_SELECT_RETURNED_ROWS", 5):
            runs = run_online_validation_for_pipeline(pipeline)

        assert [(r.status, r.error) for r in runs] == [(AutoresearchRun.Status.COMPLETED, "")]
        per_model = runs[0].metrics["per_model"]
        assert {model_id: metrics["n_scored"] for model_id, metrics in per_model.items()} == {
            str(champion.pk): 3,
            str(shadow.pk): 3,
        }
