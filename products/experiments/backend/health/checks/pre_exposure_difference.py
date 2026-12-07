"""
A difference between the variants on the primary metric before their users' first exposure. Pure functions, no I/O.

Random assignment gives variants whose users behave the same before exposure, so a difference there comes from the
assignment or from when the exposure is recorded, not from the change under test. The CUPED adjustment assumes that
there is no such difference, and it moves the results by it. The check reads the pre-exposure value that CUPED stores
with each result, so it runs only where CUPED ran on the primary metric.
"""

import math

from scipy.stats import ttest_ind_from_stats

from posthog.dataclasses import frozen

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthFindingActionKind,
    ExperimentHealthFindingCode,
    ExperimentHealthFindingSeverity,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.context import HealthContext, PreExposure, PreExposureVariant, PrimaryMetric
from products.experiments.backend.health.skips import (
    NEEDS_EXPOSURES,
    NEEDS_PRIMARY_METRIC,
    NEEDS_PRIMARY_METRIC_RESULTS,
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

# The sample ratio test's threshold. A stricter level than the results use, because the check runs on every
# calculation and a false finding questions a setup that is fine.
PRE_EXPOSURE_P_VALUE = 0.001
MINIMUM_SAMPLES_PER_VARIANT = 100

NEEDS_CUPED = "Runs when CUPED is on for the primary metric"
NO_ACTIVITY_BEFORE_EXPOSURE = (
    "Users had no activity on the primary metric before their first exposure, so the variants can't be compared"
)


@frozen
class _Comparison:
    variant: PreExposureVariant
    control_mean: float
    variant_mean: float
    p_value: float

    @property
    def difference_percentage(self) -> float | None:
        if not self.control_mean:
            return None
        return (self.variant_mean - self.control_mean) / abs(self.control_mean) * 100


@frozen
class _Readout:
    metric: PrimaryMetric
    pre_exposure: PreExposure
    comparisons: tuple[_Comparison, ...]


def pre_exposure_difference_values(ctx: HealthContext) -> CheckValues:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return {}
    return {
        ExperimentHealthValueKey.METRIC_NAME: readout.metric.name,
        ExperimentHealthValueKey.PRE_EXPOSURE_DAYS: readout.pre_exposure.lookback_days,
        ExperimentHealthValueKey.PRE_EXPOSURE_P_VALUE: min(comparison.p_value for comparison in readout.comparisons),
    }


def pre_exposure_difference_rows(ctx: HealthContext) -> CheckRows:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return ()
    return tuple(
        {
            ExperimentHealthValueKey.VARIANT: comparison.variant.key,
            ExperimentHealthValueKey.PRE_EXPOSURE_DIFFERENCE_PERCENTAGE: _round(comparison.difference_percentage),
            ExperimentHealthValueKey.PRE_EXPOSURE_P_VALUE: comparison.p_value,
            ExperimentHealthValueKey.CUPED_SHIFT_PERCENTAGE: _round(comparison.variant.cuped_shift),
        }
        for comparison in readout.comparisons
    )


_CAUSES = (
    "Common causes are a release condition that sends a group of users to one variant, a split changed during the run, "
    "a feature flag that served variants before launch, and an exposure event that fires after users already saw their "
    "variant."
)
# An experiment rule has no variant overrides, and launching leaves the rule serving as it did before.
_RULE_CAUSES = (
    "Common causes are a split changed during the run, a rule that served variants before launch, and an exposure "
    "event that fires after users already saw their variant."
)


def pre_exposure_difference(ctx: HealthContext) -> CheckOutcome:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return readout
    different = [comparison for comparison in readout.comparisons if comparison.p_value < PRE_EXPOSURE_P_VALUE]
    if not different:
        return None
    comparison = min(different, key=lambda comparison: (comparison.p_value, comparison.variant.key))
    metric, pre_exposure = readout.metric, readout.pre_exposure
    variant, control = comparison.variant.key, pre_exposure.baseline.key
    shift = comparison.variant.cuped_shift
    return ExperimentHealthFinding(
        code=ExperimentHealthFindingCode.PRE_EXPOSURE_DIFFERENCE,
        subcode=None,
        severity=ExperimentHealthFindingSeverity.WARNING,
        title="The variants differed before exposure",
        detail=" ".join(
            [
                f"In the {pre_exposure.lookback_days} days before their first exposure, {_gap(comparison, control, metric.name)} "
                f"(p < {PRE_EXPOSURE_P_VALUE}).",
                _RULE_CAUSES if ctx.on_flag_rule else _CAUSES,
                f'CUPED adjusts the results with this pre-exposure value, which moves the difference of "{variant}" '
                f"by {shift:+.1f} percentage points."
                if shift is not None
                else "CUPED adjusts the results with this pre-exposure value, so the adjusted results carry the gap.",
            ]
        ),
        evidence={
            "variant": variant,
            "control": control,
            "metric": metric.name,
            "lookback_days": pre_exposure.lookback_days,
            "control_mean": comparison.control_mean,
            "variant_mean": comparison.variant_mean,
            "difference_percentage": _round(comparison.difference_percentage),
            "p_value": comparison.p_value,
            "cuped_shift_percentage": _round(shift),
        },
        actions=(ExperimentHealthFindingActionKind.OPEN_FEATURE_FLAG_HISTORY,),
        diagnostic_ref=None,
    )


def _readout(ctx: HealthContext) -> _Readout | CheckSkip:
    if ctx.archived:
        return not_applicable(NOT_ON_ARCHIVED)
    if not ctx.is_launched:
        return not_applicable(RUNS_AFTER_LAUNCH)
    if ctx.primary_metric_count == 0:
        return not_applicable(NEEDS_PRIMARY_METRIC)
    # A warehouse-native analysis returns no CUPED covariate.
    if ctx.warehouse_native_exposures:
        return not_applicable(NEEDS_CUPED)
    metric = ctx.primary_metric
    if metric is None:
        return not_checked(PRIMARY_METRIC_UNREADABLE)
    if metric.result is None:
        return not_applicable(NEEDS_PRIMARY_METRIC_RESULTS)
    pre_exposure = metric.pre_exposure
    if pre_exposure is None:
        return not_applicable(NEEDS_CUPED)
    comparisons = _comparisons(pre_exposure)
    if isinstance(comparisons, CheckSkip):
        return comparisons
    return _Readout(metric=metric, pre_exposure=pre_exposure, comparisons=comparisons)


def _comparisons(pre_exposure: PreExposure) -> tuple[_Comparison, ...] | CheckSkip:
    baseline = pre_exposure.baseline
    if baseline.number_of_samples < MINIMUM_SAMPLES_PER_VARIANT:
        return not_applicable(NEEDS_EXPOSURES)
    sized = [variant for variant in pre_exposure.variants if variant.number_of_samples >= MINIMUM_SAMPLES_PER_VARIANT]
    if not sized:
        return not_applicable(NEEDS_EXPOSURES)
    comparisons = tuple(comparison for variant in sized if (comparison := _compare(baseline, variant)) is not None)
    # Every user had the same value before exposure, which in practice means none. That says nothing about balance, so
    # the check doesn't pass it.
    if not comparisons:
        return not_applicable(NO_ACTIVITY_BEFORE_EXPOSURE)
    return comparisons


def _compare(control: PreExposureVariant, variant: PreExposureVariant) -> _Comparison | None:
    control_moments, variant_moments = _moments(control), _moments(variant)
    if control_moments.variance == 0 and variant_moments.variance == 0:
        # Every user in each group had the same value. Equal values say nothing about balance, and different values
        # separate the groups completely.
        if control_moments.mean == variant_moments.mean:
            return None
        p_value = 0.0
    else:
        p_value = float(
            ttest_ind_from_stats(
                variant_moments.mean,
                math.sqrt(variant_moments.variance),
                variant.number_of_samples,
                control_moments.mean,
                math.sqrt(control_moments.variance),
                control.number_of_samples,
                equal_var=False,
            ).pvalue
        )
    return _Comparison(
        variant=variant,
        control_mean=control_moments.mean,
        variant_mean=variant_moments.mean,
        p_value=p_value,
    )


@frozen
class _Moments:
    mean: float
    # Unbiased: divided by n - 1.
    variance: float


def _moments(group: PreExposureVariant) -> _Moments:
    """The group's pre-exposure moments, from the sum and the sum of squares that the stored result carries."""
    n = group.number_of_samples
    mean = group.sum / n
    # Floating-point sums can make the variance of a constant slightly negative.
    variance = max(group.sum_squares / n - mean * mean, 0.0) * n / (n - 1)
    return _Moments(mean=mean, variance=variance)


def _gap(comparison: _Comparison, control: str, metric_name: str) -> str:
    variant, difference = comparison.variant.key, comparison.difference_percentage
    if difference is None:
        return (
            f'the metric "{metric_name}" was {comparison.variant_mean:.3g} per user in "{variant}" and 0 in "{control}"'
        )
    size = abs(difference)
    direction = "higher" if difference > 0 else "lower"
    return (
        f'the metric "{metric_name}" was {size:.1f}% {direction} for users in "{variant}" than in "{control}"'
        if size < 10
        else f'the metric "{metric_name}" was {size:.0f}% {direction} for users in "{variant}" than in "{control}"'
    )


def _round(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None
