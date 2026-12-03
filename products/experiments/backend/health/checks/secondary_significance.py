"""
Secondary metrics that show a significant result while the primary metric shows none, when chance alone can explain
them. Pure functions, no I/O.

The results test each secondary metric and variant against the control without a correction for the number of
comparisons, so the more comparisons an experiment makes, the more often one of them turns significant when no variant
changes anything. The finding states how often. It speaks only when no significant result would stay significant at
the level divided by the number of comparisons, because a result past that level is unlikely to be chance, and telling
its reader otherwise would be wrong. A significant increase and a significant decrease count the same way, so the goal
of a metric doesn't change the outcome.
"""

from posthog.dataclasses import frozen

from products.experiments.backend.facade.contracts import (
    ExperimentHealthFinding,
    ExperimentHealthFindingCode,
    ExperimentHealthFindingSeverity,
    ExperimentHealthValueKey,
)
from products.experiments.backend.health.checks.result_ready import (
    QUESTIONED_BY_A_WARNING,
    SIGNIFICANT_DAYS,
    WAITS_FOR_DAYS,
    results_questioned,
)
from products.experiments.backend.health.context import HealthContext, PrimaryMetric, SecondaryMetrics
from products.experiments.backend.health.skips import (
    NEEDS_PRIMARY_METRIC,
    NEEDS_PRIMARY_METRIC_RESULTS,
    NOT_AFTER_END,
    NOT_ON_ARCHIVED,
    PRIMARY_METRIC_UNREADABLE,
    RUNS_AFTER_LAUNCH,
    CheckOutcome,
    CheckSkip,
    CheckValues,
    not_applicable,
    not_checked,
)
from products.experiments.backend.logic.result_stats import MetricResultStats, VariantStats

# pinned: sent as `finding_subcode` on the health finding events.
WITHIN_CHANCE = "within_chance"

NEEDS_SECONDARY_METRIC = "Runs once the experiment has a secondary metric"
SECONDARY_METRICS_UNREADABLE = "Couldn't read the results of the secondary metrics"
# A missing result is a metric that the check hasn't read, not a metric without a significant result.
NEEDS_SECONDARY_METRIC_RESULTS = "Runs once every secondary metric has results"


@frozen
class _Readout:
    primary: PrimaryMetric
    primary_result: MetricResultStats
    secondary: SecondaryMetrics
    secondary_results: tuple[MetricResultStats, ...]


def secondary_significance_values(ctx: HealthContext) -> CheckValues:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return {}
    return {ExperimentHealthValueKey.SECONDARY_METRIC_COUNT: len(readout.secondary.metrics)}


def _readout(ctx: HealthContext) -> _Readout | CheckSkip:
    if ctx.archived:
        return not_applicable(NOT_ON_ARCHIVED)
    if not ctx.is_launched:
        return not_applicable(RUNS_AFTER_LAUNCH)
    if ctx.has_ended:
        return not_applicable(NOT_AFTER_END)
    if ctx.primary_metric_count == 0:
        return not_applicable(NEEDS_PRIMARY_METRIC)
    if ctx.secondary_metric_count == 0:
        return not_applicable(NEEDS_SECONDARY_METRIC)
    primary, secondary = ctx.primary_metric, ctx.secondary_metrics
    if primary is None:
        return not_checked(PRIMARY_METRIC_UNREADABLE)
    if secondary is None:
        return not_checked(SECONDARY_METRICS_UNREADABLE)
    if not secondary.metrics:
        return not_applicable(NEEDS_SECONDARY_METRIC)
    if primary.result is None:
        return not_applicable(NEEDS_PRIMARY_METRIC_RESULTS)
    secondary_results = tuple(metric.result for metric in secondary.metrics if metric.result is not None)
    if len(secondary_results) < len(secondary.metrics):
        return not_checked(NEEDS_SECONDARY_METRIC_RESULTS)
    return _Readout(
        primary=primary, primary_result=primary.result, secondary=secondary, secondary_results=secondary_results
    )


def secondary_significance(ctx: HealthContext) -> CheckOutcome:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return readout
    if ctx.hours_since_launch is None or ctx.hours_since_launch < SIGNIFICANT_DAYS * 24:
        return not_applicable(WAITS_FOR_DAYS)
    if results_questioned(ctx):
        return not_applicable(QUESTIONED_BY_A_WARNING)
    # A null means that validation stopped the analysis of the variant, so the results don't say it isn't significant.
    primary_variants = readout.primary_result.variants
    if not primary_variants or any(variant.significant is not False for variant in primary_variants):
        return None
    secondary = readout.secondary
    compared = [
        (index, variant)
        for index, result in enumerate(readout.secondary_results)
        for variant in result.variants
        if variant.significant is not None
    ]
    significant = [(index, variant) for index, variant in compared if variant.significant]
    if not significant:
        return None
    comparisons = len(compared)
    adjusted_bar = (1 - secondary.confidence_level) / comparisons
    if any(_beyond(variant, adjusted_bar) for _, variant in significant):
        return None
    # Two metrics can share a name, such as the default title of two metrics on one event, so this counts positions.
    significant_names = [secondary.metrics[index].name for index in dict.fromkeys(index for index, _ in significant)]
    chance_per_comparison = _chance_per_comparison(secondary)
    chance = 1 - (1 - chance_per_comparison) ** comparisons
    metric_count = len(secondary.metrics)
    level = 100 * secondary.confidence_level
    verb = "is" if len(significant_names) == 1 else "are"
    shows = "shows" if len(significant_names) == 1 else "show"
    one_in = round(1 / chance_per_comparison)
    # With several test variants, each metric makes one comparison per variant, so the counts speak of comparisons.
    several_variants = any(len(result.variants) > 1 for result in readout.secondary_results)
    each = "each comparison of a variant with the control" if several_variants else "each secondary metric"
    counted = _comparisons(comparisons) if several_variants else _secondary_metrics(metric_count)
    return ExperimentHealthFinding(
        code=ExperimentHealthFindingCode.SECONDARY_SIGNIFICANCE,
        subcode=WITHIN_CHANCE,
        severity=ExperimentHealthFindingSeverity.INFO,
        title=(
            f"{len(significant_names)} of {metric_count} secondary metrics {verb} significant, and the primary metric "
            "isn't"
        ),
        detail=" ".join(
            [
                f"{_names(significant_names)} {shows} as significant, and the primary metric "
                f'"{readout.primary.name}" doesn\'t.',
                f"Even when the variants make no difference, {each} has about a 1 in {one_in} chance of showing as "
                "significant.",
                f"With {counted}, up to {100 * chance:.0f}% of checks show at least one significant result by chance "
                "alone.",
            ]
        ),
        evidence={
            "significant_metric_count": len(significant_names),
            "secondary_metric_count": metric_count,
            "comparison_count": comparisons,
            "chance_percentage": round(100 * chance, 1),
            "confidence_level": level,
        },
        actions=(),
        diagnostic_ref="C4",
    )


def _chance_per_comparison(secondary: SecondaryMetrics) -> float:
    """How often the results call one comparison significant when the variant changes nothing. The Bayesian test calls
    a chance to win past the level at either end significant, so it has two tails of one minus the level each. The
    frequentist test is two-sided at alpha."""
    if secondary.method == "bayesian":
        return 2 * (1 - secondary.confidence_level)
    return 1 - secondary.confidence_level


def _beyond(variant: VariantStats, adjusted_bar: float) -> bool:
    """Whether a significant result stays significant at the level divided by the number of comparisons. A result
    without the value that decides counts as beyond it, so the finding never calls it chance."""
    if variant.chance_to_win is not None:
        # The smaller tail, so that a significant decrease counts like a significant increase. A metric whose goal is
        # a decrease stores the same chance to win, so its goal doesn't matter either.
        return min(variant.chance_to_win, 1 - variant.chance_to_win) < adjusted_bar
    if variant.p_value is not None:
        return variant.p_value < adjusted_bar
    return True


def _names(names: list[str]) -> str:
    quoted = [f'"{name}"' for name in names]
    if len(quoted) == 1:
        return quoted[0]
    return f"{', '.join(quoted[:-1])} and {quoted[-1]}"


def _comparisons(count: int) -> str:
    return f"{count} comparison" if count == 1 else f"{count} comparisons"


def _secondary_metrics(count: int) -> str:
    return f"{count} secondary metric" if count == 1 else f"{count} secondary metrics"
