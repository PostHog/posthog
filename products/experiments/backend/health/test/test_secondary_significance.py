from dataclasses import replace
from datetime import timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest import TestCase
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from products.experiments.backend.facade.api import get_experiment_health
from products.experiments.backend.facade.contracts import (
    ExperimentHealthCheckKey,
    ExperimentHealthCheckStatus,
    ExperimentHealthFinding,
    ExperimentHealthReaderAccess,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.checks.result_ready import QUESTIONED_BY_A_WARNING, WAITS_FOR_DAYS
from products.experiments.backend.health.checks.secondary_significance import (
    NEEDS_CURRENT_SETTINGS,
    NEEDS_PRIMARY_METRIC_ANALYSIS,
    NEEDS_SECONDARY_METRIC_ANALYSIS,
    NEEDS_SECONDARY_METRIC_RESULTS,
    SECONDARY_METRICS_UNREADABLE,
    TURNED_OFF,
    WITHIN_CHANCE,
    secondary_significance,
    secondary_significance_values,
)
from products.experiments.backend.health.context import (
    ExposureCohort,
    ExposureEvents,
    HealthContext,
    PrimaryMetric,
    SecondaryMetric,
    SecondaryMetrics,
)
from products.experiments.backend.health.secondary_metrics import (
    SECONDARY_SIGNIFICANCE_DISABLED_FLAG,
    load_secondary_metrics,
)
from products.experiments.backend.health.skips import CheckOutcome, not_applicable, not_checked
from products.experiments.backend.health.test.factories import RUNNING_CONTEXT
from products.experiments.backend.logic.result_stats import BaselineStats, MetricResultStats, StatsMethod, VariantStats
from products.experiments.backend.metric_calculation.config import build_calculation_configs
from products.experiments.backend.models.experiment import Experiment, ExperimentMetricResult
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.running_time_target import RunningTimeTarget
from products.feature_flags.backend.models.feature_flag import FeatureFlag

NO_QUERIES = ExperimentHealthReaderAccess(
    can_read_flag_history=False,
    can_query_events=False,
    denied_event_properties=frozenset(),
    restricted_properties=frozenset(),
)
FLAT = 0.6
# Each variant is a chance to win, or a p-value for the frequentist method; None stands for a variant without an
# analysis.
Variants = list[float | None]


def _result(method: StatsMethod, variants: Variants, *, level: float = 0.95) -> MetricResultStats:
    def variant(key: str, value: float | None) -> VariantStats:
        if value is None:
            significant = None
        elif method == "bayesian":
            significant = value > level or value < 1 - level
        else:
            significant = value < 1 - level
        return VariantStats(
            key=key,
            number_of_samples=1000,
            mean=0.1,
            interval=None,
            chance_to_win=value if method == "bayesian" else None,
            p_value=value if method == "frequentist" else None,
            significant=significant,
        )

    return MetricResultStats(
        method=method,
        baseline=BaselineStats(key="control", number_of_samples=1000, mean=0.1),
        variants=tuple(variant(f"test-{index}", value) for index, value in enumerate(variants)),
    )


def _context(
    secondary: list[Variants | None],
    *,
    primary: Variants | None = None,
    method: StatsMethod = "bayesian",
    level: float = 0.95,
    **changes: Any,
) -> HealthContext:
    return replace(
        RUNNING_CONTEXT,
        secondary_metric_count=len(secondary),
        primary_metric=PrimaryMetric(
            name="Purchase",
            is_funnel=True,
            target=RunningTimeTarget(minimum_detectable_effect=30, recommended_sample_size=None),
            result=_result(method, primary or [0.5 if method == "frequentist" else FLAT], level=level),
        ),
        secondary_metrics=SecondaryMetrics(
            metrics=tuple(
                SecondaryMetric(
                    name=f"Step {index + 1}",
                    result=_result(method, variants, level=level) if variants is not None else None,
                )
                for index, variants in enumerate(secondary)
            ),
            method=method,
            confidence_level=level,
        ),
        **changes,
    )


def _subcode_or_skip(outcome: CheckOutcome) -> object:
    return outcome.subcode if isinstance(outcome, ExperimentHealthFinding) else outcome


def _from_earlier_settings(ctx: HealthContext, *, primary: bool) -> HealthContext:
    assert ctx.primary_metric is not None and ctx.secondary_metrics is not None
    if primary:
        return replace(ctx, primary_metric=replace(ctx.primary_metric, result_from_earlier_settings=True))
    first, *rest = ctx.secondary_metrics.metrics
    metrics = (replace(first, result_from_earlier_settings=True), *rest)
    return replace(ctx, secondary_metrics=replace(ctx.secondary_metrics, metrics=metrics))


BORDERLINE_STEPS = _context([[0.81], [0.62], [0.968], [0.957], [0.982], [0.7]])


class TestSecondarySignificance(TestCase):
    @parameterized.expand(
        [
            ("borderline_increases", BORDERLINE_STEPS, WITHIN_CHANCE),
            ("borderline_decrease", _context([[0.02], [0.5], [0.5]]), WITHIN_CHANCE),
            ("strong_increase", _context([[0.999], [0.5], [0.5], [0.5], [0.5], [0.5]]), None),
            ("strong_decrease", _context([[0.0005], [0.97], [0.5], [0.5], [0.5], [0.5]]), None),
            ("no_significant_secondary", _context([[0.9], [0.1]]), None),
            ("primary_significant", _context([[0.97], [0.5]], primary=[0.99]), None),
            (
                "primary_significant_next_to_a_variant_without_an_analysis",
                _context([[0.97]], primary=[0.99, None]),
                None,
            ),
            # A tail of 0.015 is beyond chance at 0.05 / 2 comparisons, and within it at 0.05 / 4.
            ("one_variant", _context([[0.985], [0.5]]), None),
            ("two_variants", _context([[0.985, 0.5], [0.5, 0.5]]), WITHIN_CHANCE),
            ("frequentist_borderline", _context([[0.03], [0.5]], method="frequentist"), WITHIN_CHANCE),
            ("frequentist_strong", _context([[0.01], [0.5]], method="frequentist"), None),
            ("bayesian_at_90", _context([[0.93], [0.5]], level=0.9), WITHIN_CHANCE),
        ]
    )
    def test_reports_significant_secondary_metrics_that_chance_can_explain(
        self, _name: str, ctx: HealthContext, expected: str | None
    ) -> None:
        self.assertEqual(_subcode_or_skip(secondary_significance(ctx)), expected)

    def test_states_the_counts_and_the_chance(self) -> None:
        finding = secondary_significance(BORDERLINE_STEPS)

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertEqual(finding.title, "3 secondary metrics are significant, and this could be chance")
        self.assertEqual(
            finding.detail,
            '"Step 3", "Step 4" and "Step 5" show as significant, but the primary metric "Purchase" doesn\'t. Every '
            "metric you track is another chance for a random difference to look real. With the Bayesian method at a "
            "95% confidence level, about 1 in 10 metrics shows as significant by chance. The measured results in this "
            "experiment aren't strong enough to rule that out.",
        )
        self.assertEqual(
            finding.evidence,
            {
                "significant_metric_count": 3,
                "secondary_metric_count": 6,
                "comparison_count": 6,
                "confidence_level": 95,
                "adjusted_confidence_level": 99.2,
            },
        )
        self.assertEqual(finding.actions, ())
        self.assertEqual(
            secondary_significance_values(BORDERLINE_STEPS),
            {
                ExperimentHealthValueKey.SECONDARY_METRIC_COUNT: 6,
                ExperimentHealthValueKey.SIGNIFICANT_SECONDARY_METRIC_COUNT: 3,
                ExperimentHealthValueKey.STATS_METHOD: "bayesian",
                ExperimentHealthValueKey.CONFIDENCE_LEVEL_PERCENTAGE: 95,
            },
        )

    def test_counts_significant_metrics_that_share_a_name(self) -> None:
        assert BORDERLINE_STEPS.secondary_metrics is not None
        unnamed = replace(
            BORDERLINE_STEPS.secondary_metrics,
            metrics=tuple(
                replace(metric, name="Mean purchase") for metric in BORDERLINE_STEPS.secondary_metrics.metrics
            ),
        )

        finding = secondary_significance(replace(BORDERLINE_STEPS, secondary_metrics=unnamed))

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertEqual(finding.title, "3 secondary metrics are significant, and this could be chance")
        self.assertEqual(finding.evidence["significant_metric_count"], 3)

    @parameterized.expand(
        [
            (
                "two_variants",
                _context([[0.985, 0.5], [0.5, 0.5]]),
                "about 1 in 10 results shows as significant by chance. The measured result in this experiment isn't "
                "strong enough",
            ),
            (
                "frequentist",
                _context([[0.03], [0.5]], method="frequentist"),
                "With the Frequentist method at a 95% confidence level, about 1 in 20 metrics shows as significant by "
                "chance.",
            ),
        ]
    )
    def test_states_the_chance_for_the_method_and_the_variants(
        self, _name: str, ctx: HealthContext, expected: str
    ) -> None:
        finding = secondary_significance(ctx)

        assert isinstance(finding, ExperimentHealthFinding)
        self.assertIn(expected, finding.detail)

    @parameterized.expand(
        [
            (
                "a_secondary_metric_without_a_result",
                _context([[0.97], None]),
                not_checked(NEEDS_SECONDARY_METRIC_RESULTS),
            ),
            (
                "secondary_metrics_not_read",
                replace(BORDERLINE_STEPS, secondary_metrics=None),
                not_checked(SECONDARY_METRICS_UNREADABLE),
            ),
            ("first_days", replace(BORDERLINE_STEPS, hours_since_launch=48), not_applicable(WAITS_FOR_DAYS)),
            (
                "a_bias_warning",
                replace(
                    BORDERLINE_STEPS,
                    exposure_events=ExposureEvents(
                        custom_event=None,
                        required_flag_key="flag",
                        variant_property="$feature_flag_response",
                        flag_key_filters=(),
                        cohort_ids=(7,),
                        member_cohort_ids=frozenset({7}),
                    ),
                    exposure_cohorts=(ExposureCohort(id=7, name="Paying users", is_static=False),),
                ),
                not_applicable(QUESTIONED_BY_A_WARNING),
            ),
            (
                "a_primary_variant_without_an_analysis",
                _context([[0.97], [0.5]], primary=[FLAT, None]),
                not_checked(NEEDS_PRIMARY_METRIC_ANALYSIS),
            ),
            (
                "a_secondary_result_under_earlier_settings",
                _from_earlier_settings(BORDERLINE_STEPS, primary=False),
                not_checked(NEEDS_CURRENT_SETTINGS),
            ),
            (
                "the_primary_result_under_earlier_settings",
                _from_earlier_settings(BORDERLINE_STEPS, primary=True),
                not_checked(NEEDS_CURRENT_SETTINGS),
            ),
            (
                "no_secondary_variant_with_an_analysis",
                _context([[None], [None]]),
                not_checked(NEEDS_SECONDARY_METRIC_ANALYSIS),
            ),
        ]
    )
    def test_says_why_it_did_not_look(self, _name: str, ctx: HealthContext, expected: CheckOutcome) -> None:
        self.assertEqual(secondary_significance(ctx), expected)


MEAN = {"kind": "ExperimentMetric", "metric_type": "mean", "source": {"kind": "EventsNode", "event": "purchase"}}


class TestSecondarySignificanceFromStoredResults(BaseTest):
    @parameterized.expand(
        [
            ("current_settings", False, False, (ExperimentHealthCheckStatus.FINDING, None)),
            ("earlier_settings", True, False, (ExperimentHealthCheckStatus.NOT_CHECKED, NEEDS_CURRENT_SETTINGS)),
            ("kill_switch_on", False, True, (ExperimentHealthCheckStatus.NOT_APPLICABLE, TURNED_OFF)),
        ]
    )
    def test_reads_the_stored_results_of_the_secondary_metrics(
        self,
        _name: str,
        clicks_under_earlier_settings: bool,
        kill_switch_on: bool,
        expected: tuple[str, str | None],
    ) -> None:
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
        now = timezone.now()
        start = now - timedelta(days=10)
        experiment = Experiment.objects.create(
            team=self.team,
            name="checkout",
            feature_flag=flag,
            start_date=start,
            metrics=[{**MEAN, "uuid": "revenue"}],
            metrics_secondary=[{**MEAN, "uuid": "clicks", "name": "Clicks"}, {**MEAN, "uuid": "views"}],
        )
        chance_to_win = {"revenue": 0.6, "clicks": 0.97, "views": 0.4}
        for calculation_config in build_calculation_configs(experiment):
            value = chance_to_win[calculation_config.metric_id]
            earlier = clicks_under_earlier_settings and calculation_config.metric_id == "clicks"
            ExperimentMetricResult.objects.create(
                experiment=experiment,
                metric_uuid=calculation_config.metric_id,
                fingerprint="0" * 64 if earlier else calculation_config.calculation_key(),
                display_key=calculation_config.legacy_key() if earlier else None,
                query_from=start,
                query_to=now - timedelta(hours=2),
                completed_at=now - timedelta(hours=2),
                status=ExperimentMetricResult.Status.COMPLETED,
                result={
                    "baseline": {"key": "control", "number_of_samples": 1000, "sum": 5000, "sum_squares": 50000},
                    "variant_results": [
                        {
                            "key": "test",
                            "method": "bayesian",
                            "number_of_samples": 1000,
                            "sum": 5100,
                            "sum_squares": 51000,
                            "credible_interval": [-0.01, 0.05],
                            "chance_to_win": value,
                            "significant": value > 0.95 or value < 0.05,
                        }
                    ],
                },
            )

        with patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda key, *args, **kwargs: kill_switch_on and key == SECONDARY_SIGNIFICANCE_DISABLED_FLAG,
        ):
            health = get_experiment_health(
                team_id=self.team.id, experiment_id=experiment.id, reader_access=NO_QUERIES, user=self.user
            )

        check = next(c for c in health.checks if c.key == ExperimentHealthCheckKey.SECONDARY_SIGNIFICANCE)
        self.assertEqual((check.status, check.reason), expected)

    def test_reads_one_result_per_secondary_metric(self) -> None:
        flag = FeatureFlag.objects.create(
            team=self.team,
            key="count-flag",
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
        query_counts = []
        for secondary_count in (1, 4):
            experiment = Experiment.objects.create(
                team=self.team,
                name=f"count {secondary_count}",
                feature_flag=flag,
                start_date=timezone.now() - timedelta(days=10),
                metrics=[{**MEAN, "uuid": "revenue"}],
                metrics_secondary=[{**MEAN, "uuid": f"metric-{index}"} for index in range(secondary_count)],
            )
            experiment = Experiment.objects.get(id=experiment.id)
            with CaptureQueriesContext(connection) as queries:
                load_secondary_metrics(experiment, team_config=TeamExperimentsConfig(team=self.team))
            query_counts.append(len(queries.captured_queries))

        self.assertEqual(query_counts[1] - query_counts[0], 3)
