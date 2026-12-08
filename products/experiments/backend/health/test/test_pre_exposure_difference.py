from dataclasses import replace
from datetime import timedelta

from posthog.test.base import BaseTest
from unittest import TestCase

from django.utils import timezone

from parameterized import parameterized

from products.experiments.backend.facade.api import get_experiment_health
from products.experiments.backend.facade.contracts import (
    ExperimentHealthCheckKey,
    ExperimentHealthCheckStatus,
    ExperimentHealthFinding,
    ExperimentHealthFindingCode,
    ExperimentHealthFindingSeverity,
    ExperimentHealthReaderAccess,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.checks.pre_exposure_difference import (
    NEEDS_CUPED,
    NO_ACTIVITY_BEFORE_EXPOSURE,
    pre_exposure_difference,
    pre_exposure_difference_rows,
    pre_exposure_difference_values,
)
from products.experiments.backend.health.context import HealthContext, PreExposure, PreExposureVariant, PrimaryMetric
from products.experiments.backend.health.skips import NEEDS_EXPOSURES, CheckSkip
from products.experiments.backend.health.test.factories import DRAFT, RUNNING_CONTEXT
from products.experiments.backend.logic.result_stats import BaselineStats, MetricResultStats
from products.experiments.backend.metric_calculation.config import build_primary_calculation_configs
from products.experiments.backend.models.experiment import Experiment, ExperimentMetricResult
from products.experiments.backend.running_time_target import RunningTimeTarget
from products.feature_flags.backend.models.feature_flag import FeatureFlag

Status = ExperimentHealthCheckStatus
NO_QUERIES = ExperimentHealthReaderAccess(
    can_read_flag_history=False,
    can_query_events=False,
    denied_event_properties=frozenset(),
    restricted_properties=frozenset(),
)


def _group(
    key: str, n: int, mean: float, variance: float = 1.0, cuped_shift: float | None = None
) -> PreExposureVariant:
    return PreExposureVariant(
        key=key,
        number_of_samples=n,
        sum=n * mean,
        sum_squares=variance * (n - 1) + n * mean * mean,
        cuped_shift=cuped_shift,
    )


def _context(
    *variants: PreExposureVariant, control: PreExposureVariant | None = None, has_covariate: bool = True
) -> HealthContext:
    baseline = control or _group("control", 1000, 1.0)
    metric = PrimaryMetric(
        name="Purchases",
        is_funnel=False,
        target=RunningTimeTarget(minimum_detectable_effect=30, recommended_sample_size=None),
        result=MetricResultStats(
            method="bayesian",
            baseline=BaselineStats(key=baseline.key, number_of_samples=baseline.number_of_samples, mean=1.0),
            variants=(),
        ),
        pre_exposure=PreExposure(lookback_days=14, baseline=baseline, variants=variants) if has_covariate else None,
    )
    return replace(RUNNING_CONTEXT, primary_metric_count=1, primary_metric=metric)


# 1,000 users a side with a standard deviation of 1: a gap of 0.3 is z of about 6.7, a gap of 0.1 about 2.2.
DIFFERENT = _context(_group("test", 1000, 1.3, cuped_shift=-12.34))


class TestPreExposureDifference(TestCase):
    @parameterized.expand(
        [
            ("different_before_exposure", DIFFERENT, "test"),
            ("same_before_exposure", _context(_group("test", 1000, 1.0)), None),
            ("significant_at_5_percent_only", _context(_group("test", 1000, 1.1)), None),
            (
                "names_the_variant_with_the_smallest_p_value",
                _context(_group("a", 1000, 1.2), _group("b", 1000, 1.4)),
                "b",
            ),
            # A normal approximation gives p = 0.00089 here, while Welch's t-test with 198 degrees of freedom gives 0.00106.
            (
                "welch_degrees_of_freedom_at_the_threshold",
                _context(_group("test", 100, 1.47), control=_group("control", 100, 1.0)),
                None,
            ),
            (
                "every_user_had_one_value_and_the_variants_differ",
                _context(_group("test", 1000, 1.0, variance=0.0), control=_group("control", 1000, 0.0, variance=0.0)),
                "test",
            ),
            (
                "a_variant_under_the_minimum_is_not_compared",
                _context(_group("small", 50, 3.0), _group("test", 1000, 1.0)),
                None,
            ),
        ]
    )
    def test_reports_a_variant_that_differed_before_exposure(
        self, _name: str, ctx: HealthContext, expected_variant: str | None
    ) -> None:
        finding = pre_exposure_difference(ctx)

        self.assertEqual(
            finding.evidence["variant"] if isinstance(finding, ExperimentHealthFinding) else finding, expected_variant
        )

    @parameterized.expand(
        [
            ("with_the_cuped_shift", -12.34, 'moves the difference of "test" by -12.3 percentage points'),
            ("without_the_cuped_shift", None, "so the adjusted results carry the gap"),
        ]
    )
    def test_states_the_gap_and_what_cuped_does_with_it(
        self, _name: str, cuped_shift: float | None, cuped_sentence: str
    ) -> None:
        finding = pre_exposure_difference(_context(_group("test", 1000, 1.3, cuped_shift=cuped_shift)))

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertEqual(
            (finding.code, finding.severity, finding.evidence["difference_percentage"]),
            (ExperimentHealthFindingCode.PRE_EXPOSURE_DIFFERENCE, ExperimentHealthFindingSeverity.WARNING, 30.0),
        )
        self.assertIn('was 30% higher for users in "test" than in "control"', finding.detail)
        self.assertIn(cuped_sentence, finding.detail)

    @parameterized.expand([("v1", False, "a release condition"), ("rule", True, "a rule that served variants")])
    def test_names_the_causes_of_its_setup(self, _name: str, on_flag_rule: bool, cause: str) -> None:
        finding = pre_exposure_difference(replace(DIFFERENT, on_flag_rule=on_flag_rule))

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertIn(cause, finding.detail)
        self.assertEqual("release condition" in finding.detail, not on_flag_rule)

    @parameterized.expand(
        [
            ("draft", replace(DIFFERENT, **DRAFT), Status.NOT_APPLICABLE, None),
            ("unreadable_primary_metric", replace(DIFFERENT, primary_metric=None), Status.NOT_CHECKED, None),
            (
                "no_cuped_covariate",
                _context(_group("test", 1000, 1.3), has_covariate=False),
                Status.NOT_APPLICABLE,
                NEEDS_CUPED,
            ),
            (
                "warehouse_native_exposures",
                replace(DIFFERENT, warehouse_native_exposures=True),
                Status.NOT_APPLICABLE,
                NEEDS_CUPED,
            ),
            (
                "nobody_had_a_value_before_exposure",
                _context(_group("test", 1000, 0.0, variance=0.0), control=_group("control", 1000, 0.0, variance=0.0)),
                Status.NOT_APPLICABLE,
                NO_ACTIVITY_BEFORE_EXPOSURE,
            ),
            (
                "too_few_users",
                _context(_group("test", 99, 3.0), control=_group("control", 99, 1.0)),
                Status.NOT_APPLICABLE,
                NEEDS_EXPOSURES,
            ),
        ]
    )
    def test_says_why_it_did_not_compare(
        self, _name: str, ctx: HealthContext, expected: Status, reason: str | None
    ) -> None:
        outcome = pre_exposure_difference(ctx)

        assert isinstance(outcome, CheckSkip)
        self.assertEqual(outcome.status, expected)
        if reason is not None:
            self.assertEqual(outcome.reason, reason)

    def test_reads_every_compared_variant(self) -> None:
        ctx = _context(_group("test", 1000, 1.3, cuped_shift=-12.34), _group("same", 1000, 1.0))

        self.assertEqual(
            (
                dict(pre_exposure_difference_values(ctx))[ExperimentHealthValueKey.PRE_EXPOSURE_DAYS],
                [
                    (
                        row[ExperimentHealthValueKey.VARIANT],
                        row[ExperimentHealthValueKey.PRE_EXPOSURE_DIFFERENCE_PERCENTAGE],
                        row[ExperimentHealthValueKey.CUPED_SHIFT_PERCENTAGE],
                    )
                    for row in pre_exposure_difference_rows(ctx)
                ],
            ),
            (14, [("test", 30.0, -12.3), ("same", 0.0, None)]),
        )


class TestPreExposureDifferenceFromStoredResults(BaseTest):
    def test_reads_the_cuped_covariate_of_the_primary_metrics_current_result(self) -> None:
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="checkout-flag",
            created_by=self.user,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 50},
                        {"key": "test", "rollout_percentage": 50},
                    ]
                },
            },
        )
        launched_at = timezone.now() - timedelta(days=3)
        experiment = Experiment.objects.create(
            team=self.team,
            name="checkout",
            feature_flag=flag,
            start_date=launched_at,
            stats_config={"cuped": {"enabled": True, "lookback_days": 7}},
            metrics=[
                {
                    "kind": "ExperimentMetric",
                    "metric_type": "mean",
                    "uuid": "purchases",
                    "source": {"kind": "EventsNode", "event": "purchase", "math": "total"},
                }
            ],
        )
        # The variant's users made 0.5 more purchases each before exposure. Post and pre values correlate with a
        # pooled slope of about 0.69, so CUPED takes 0.35 purchases off the variant's difference of 0.2, which is -17.4
        # points of the control's mean of 2.
        ExperimentMetricResult.objects.create(
            experiment=experiment,
            metric_uuid="purchases",
            fingerprint=build_primary_calculation_configs(experiment)[0].calculation_key(),
            query_from=launched_at,
            query_to=timezone.now(),
            completed_at=timezone.now(),
            status=ExperimentMetricResult.Status.COMPLETED,
            result={
                "baseline": {
                    "key": "control",
                    "number_of_samples": 1000,
                    "sum": 2000,
                    "sum_squares": 6000,
                    "covariate_sum": 1000,
                    "covariate_sum_squares": 2000,
                    "covariate_sum_product": 2800,
                },
                "variant_results": [
                    {
                        "key": "test",
                        "method": "bayesian",
                        "number_of_samples": 1000,
                        "sum": 2200,
                        "sum_squares": 7000,
                        "covariate_sum": 1500,
                        "covariate_sum_squares": 3500,
                        "covariate_sum_product": 4100,
                        "credible_interval": [0.0, 0.2],
                        "chance_to_win": 0.9,
                        "significant": False,
                    }
                ],
            },
        )

        health = get_experiment_health(
            team_id=self.team.id, experiment_id=experiment.id, reader_access=NO_QUERIES, user=self.user
        )

        finding = next(
            finding
            for finding in health.findings
            if finding.code == ExperimentHealthFindingCode.PRE_EXPOSURE_DIFFERENCE
        )
        check = next(check for check in health.checks if check.key == ExperimentHealthCheckKey.PRE_EXPOSURE_DIFFERENCE)
        self.assertEqual(
            (
                check.status,
                finding.evidence["lookback_days"],
                finding.evidence["difference_percentage"],
                finding.evidence["cuped_shift_percentage"],
            ),
            (Status.FINDING, 7, 50.0, -17.4),
        )
