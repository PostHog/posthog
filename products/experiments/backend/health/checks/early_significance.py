"""
A significant result that is smaller than the effect the sample can detect, before the sample reaches the plan. Pure
functions, no I/O.

On a small sample, a difference that reaches significance by chance is larger than the real one, so such a result often
shrinks or goes away as more users arrive. A large difference is reliable on a small sample too, so the check compares
the observed difference with the smallest one the sample can detect, by the running-time estimate's formula.

Sequential testing keeps a significant result valid at any sample, so "wait for the planned sample" doesn't apply to it.
The check skips such an experiment. The skip loses no finding: a sequential test needs a larger difference for
significance than the formula's detectable one at every sample, so such a result is never below the detectable effect
unless the two variance estimates differ.
"""

from posthog.dataclasses import frozen

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthFindingCode,
    ExperimentHealthFindingSeverity,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.context import HealthContext, PrimaryMetric
from products.experiments.backend.health.skips import (
    NEEDS_EXPOSURES,
    NEEDS_PRIMARY_METRIC,
    NEEDS_PRIMARY_METRIC_RESULTS,
    NOT_AFTER_END,
    NOT_ON_ARCHIVED,
    PRIMARY_METRIC_UNREADABLE,
    RUNS_AFTER_LAUNCH,
    CheckOutcome,
    CheckRows,
    CheckSkip,
    CheckValues,
    not_applicable,
    not_checked,
)
from products.experiments.backend.logic.result_stats import MetricResultStats, VariantStats
from products.experiments.backend.running_time_calculator import calculate_detectable_effect
from products.experiments.backend.running_time_target import RunningTimeTarget

# pinned: sent as `finding_subcode` on the health finding events.
BELOW_DETECTABLE_EFFECT = "below_detectable_effect"

# The results page shows results from 50 exposures (`EXPERIMENT_MIN_EXPOSURES_FOR_RESULTS` in
# products/experiments/frontend/constants.ts). Keep the two in step, so that the note never names a result the page hides.
MIN_SAMPLES_FOR_RESULTS = 50
FUNNEL_ONLY = "Runs on funnel primary metrics only"
NOT_WITH_SEQUENTIAL_TESTING = "Doesn't run with sequential testing, which allows a decision before the planned sample"


@frozen
class _Comparison:
    variant: VariantStats
    # Relative to the control, as percentages.
    observed: float
    detectable: float
    significant: bool


@frozen
class _Readout:
    metric: PrimaryMetric
    samples: int
    planned_samples: int | None
    comparisons: tuple[_Comparison, ...]


def early_significance_values(ctx: HealthContext) -> CheckValues:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return {}
    return {
        ExperimentHealthValueKey.METRIC_NAME: readout.metric.name,
        ExperimentHealthValueKey.SAMPLE_COUNT: readout.samples,
        ExperimentHealthValueKey.PLANNED_SAMPLE_COUNT: readout.planned_samples,
    }


def early_significance_rows(ctx: HealthContext) -> CheckRows:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return ()
    return tuple(
        {
            ExperimentHealthValueKey.VARIANT: comparison.variant.key,
            ExperimentHealthValueKey.DIFFERENCE_PERCENTAGE: round(comparison.observed, 1),
            ExperimentHealthValueKey.DETECTABLE_DIFFERENCE_PERCENTAGE: round(comparison.detectable, 1),
            ExperimentHealthValueKey.SIGNIFICANT: comparison.significant,
        }
        for comparison in readout.comparisons
    )


def _readout(ctx: HealthContext) -> _Readout | CheckSkip:
    """The sample and the comparison of each variant with the control, or why the check doesn't look."""
    if ctx.archived:
        return not_applicable(NOT_ON_ARCHIVED)
    if not ctx.is_launched:
        return not_applicable(RUNS_AFTER_LAUNCH)
    # After the end the decision is made, and "wait for the planned sample" can't be followed.
    if ctx.has_ended:
        return not_applicable(NOT_AFTER_END)
    if ctx.primary_metric_count == 0:
        return not_applicable(NEEDS_PRIMARY_METRIC)
    # The schema allows a warehouse-native source on a mean or a ratio metric only.
    if ctx.warehouse_native_exposures:
        return not_applicable(FUNNEL_ONLY)
    metric = ctx.primary_metric
    if metric is None:
        return not_checked(PRIMARY_METRIC_UNREADABLE)
    if not metric.is_funnel:
        return not_applicable(FUNNEL_ONLY)
    # A result from earlier settings may predate sequential testing, and its stored response doesn't say. Reading it as
    # fixed-horizon is safe, for the reason that the module docstring gives for the skip.
    if metric.sequential_testing and not metric.result_from_earlier_settings:
        return not_applicable(NOT_WITH_SEQUENTIAL_TESTING)
    result, samples = metric.result, metric.samples
    if result is None or samples is None:
        return not_applicable(NEEDS_PRIMARY_METRIC_RESULTS)
    if result.number_of_samples < MIN_SAMPLES_FOR_RESULTS:
        return not_applicable(NEEDS_EXPOSURES)
    control_rate = result.baseline.mean or 0
    if not 0 < control_rate < 1:
        return not_applicable("Runs once the control group's conversion rate is above 0% and below 100%")
    return _Readout(
        metric=metric,
        samples=samples,
        planned_samples=metric.target.recommended_sample_size,
        comparisons=tuple(_comparisons(result, control_rate, metric.target)),
    )


def early_significance(ctx: HealthContext) -> CheckOutcome:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return readout
    metric, samples, planned_samples = readout.metric, readout.samples, readout.planned_samples
    if planned_samples is None or samples >= planned_samples:
        return None
    below_detectable = [
        comparison
        for comparison in readout.comparisons
        if comparison.significant and abs(comparison.observed) < comparison.detectable
    ]
    if not below_detectable:
        return None
    comparison = min(
        below_detectable,
        key=lambda comparison: (abs(comparison.observed) / comparison.detectable, comparison.variant.key),
    )
    return ExperimentHealthFinding(
        code=ExperimentHealthFindingCode.EARLY_SIGNIFICANCE,
        subcode=BELOW_DETECTABLE_EFFECT,
        severity=ExperimentHealthFindingSeverity.INFO,
        title="Significant result on a small sample",
        detail=" ".join(
            [
                f'The variant "{comparison.variant.key}" shows a {comparison.observed:+.0f}% difference on the metric '
                f'"{metric.name}", which is significant.',
                f"With {samples:,} users so far, the experiment can reliably detect differences of about "
                f"{comparison.detectable:.0f}% or more, so this difference may shrink or go away as more users arrive.",
                "Each time you check a running experiment, random noise gets another chance to look like a real "
                "result.",
                f"The running time estimate needs about {planned_samples:,} users to detect a "
                f"{metric.target.minimum_detectable_effect:g}% difference.",
                "Wait for that sample before you decide.",
                "Next time, if you want to check results while an experiment runs, use the Frequentist method with "
                "sequential testing. It keeps the chance of a false alarm where your confidence level sets it, "
                "however often you look, but needs more users to show a small difference.",
            ]
        ),
        evidence={
            "variant": comparison.variant.key,
            "observed_effect": round(comparison.observed, 1),
            "detectable_effect": round(comparison.detectable, 1),
            "minimum_detectable_effect": metric.target.minimum_detectable_effect,
            "samples": samples,
            "planned_samples": planned_samples,
        },
        actions=(),
        diagnostic_ref=None,
    )


def _comparisons(result: MetricResultStats, control_rate: float, target: RunningTimeTarget) -> list[_Comparison]:
    comparisons: list[_Comparison] = []
    for variant in result.variants:
        if variant.interval is None:
            continue
        # The variances and the level that the running time target uses, so CUPED applies here too. Without the
        # variances, p(1-p) of the control.
        variance = target.variances.get(variant.key)
        detectable = calculate_detectable_effect(
            "funnel",
            control_rate,
            result.baseline.number_of_samples,
            variant.number_of_samples,
            variance=variance.control if variance else None,
            variant_variance=variance.variant if variance else None,
            confidence_level=target.confidence_level,
        )
        if detectable is not None:
            # The difference the results page shows, from the analysis itself, so CUPED and the Bayesian model apply.
            comparisons.append(
                _Comparison(
                    variant=variant,
                    observed=100 * variant.interval.midpoint,
                    detectable=detectable,
                    significant=variant.significant is True,
                )
            )
    return comparisons
