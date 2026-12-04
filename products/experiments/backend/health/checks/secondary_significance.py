"""
Secondary metrics that show a significant result while the primary metric shows none, when chance alone can explain
them. Pure functions, no I/O.

The results test each secondary metric and variant against the control without a correction for the number of
comparisons, so the more comparisons an experiment makes, the more often one of them turns significant when no variant
changes anything. The finding states how often a single comparison does. It speaks only when no significant result
would stay significant at the level divided by the number of comparisons, because a result past that level is unlikely
to be chance, and telling its reader otherwise would be wrong. A significant increase and a significant decrease count
the same way, so the goal of a metric doesn't change the outcome.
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
TURNED_OFF = "PostHog turned this check off for now"
SECONDARY_METRICS_UNREADABLE = "Couldn't read the results of the secondary metrics"
# A missing result is a metric that the check hasn't read, not a metric without a significant result.
NEEDS_SECONDARY_METRIC_RESULTS = "Runs once every secondary metric has results"
NEEDS_PRIMARY_METRIC_ANALYSIS = "Runs once the primary metric has results for every variant"
NEEDS_SECONDARY_METRIC_ANALYSIS = "Runs once a secondary metric has results for a variant"
# A result under earlier settings marks its variants significant at its own level, which the text and the cutoff of
# the check don't use.
NEEDS_CURRENT_SETTINGS = "Runs once the results are recalculated with the current settings"


@frozen
class _Readout:
    primary: PrimaryMetric
    primary_result: MetricResultStats
    secondary: SecondaryMetrics
    secondary_results: tuple[MetricResultStats, ...]

    @property
    def compared(self) -> list[tuple[int, VariantStats]]:
        """Each analyzed variant of a secondary metric, with the position of its metric. Two metrics can share a name,
        such as the default title of two metrics on one event, so the position tells them apart."""
        return [
            (index, variant)
            for index, result in enumerate(self.secondary_results)
            for variant in result.variants
            if variant.significant is not None
        ]

    @property
    def adjusted_bar(self) -> float:
        return (1 - self.secondary.confidence_level) / max(len(self.compared), 1)


def secondary_significance_values(ctx: HealthContext) -> CheckValues:
    readout = _readout(ctx)
    if isinstance(readout, CheckSkip):
        return {}
    secondary = readout.secondary
    significant_metrics = {index for index, variant in readout.compared if variant.significant}
    return {
        ExperimentHealthValueKey.SECONDARY_METRIC_COUNT: len(secondary.metrics),
        ExperimentHealthValueKey.SIGNIFICANT_SECONDARY_METRIC_COUNT: len(significant_metrics),
        ExperimentHealthValueKey.STATS_METHOD: secondary.method,
        ExperimentHealthValueKey.CONFIDENCE_LEVEL_PERCENTAGE: _percentage(secondary.confidence_level),
    }


def _not_applicable(ctx: HealthContext) -> CheckSkip | None:
    if ctx.secondary_significance_disabled:
        return not_applicable(TURNED_OFF)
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
    return None


def _readout(ctx: HealthContext) -> _Readout | CheckSkip:
    skip = _not_applicable(ctx)
    if skip is not None:
        return skip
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
    if primary.result_from_earlier_settings or any(metric.result_from_earlier_settings for metric in secondary.metrics):
        return not_checked(NEEDS_CURRENT_SETTINGS)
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
    primary_variants = readout.primary_result.variants
    if any(variant.significant for variant in primary_variants):
        return None
    # A null means that validation stopped the analysis of the variant, so the results don't say it isn't significant.
    if not primary_variants or any(variant.significant is None for variant in primary_variants):
        return not_checked(NEEDS_PRIMARY_METRIC_ANALYSIS)
    compared = readout.compared
    if not compared:
        return not_checked(NEEDS_SECONDARY_METRIC_ANALYSIS)
    significant = [(index, variant) for index, variant in compared if variant.significant]
    if not significant:
        return None
    if any(_beyond(variant, readout.adjusted_bar) for _, variant in significant):
        return None
    secondary = readout.secondary
    significant_names = [secondary.metrics[index].name for index in dict.fromkeys(index for index, _ in significant)]
    chance_per_comparison = _chance_per_comparison(secondary)
    metric_count = len(secondary.metrics)
    # With several test variants, each metric makes one comparison per variant, so the text counts results.
    several_variants = any(len(result.variants) > 1 for result in readout.secondary_results)
    one_significant = len(significant_names) == 1
    return ExperimentHealthFinding(
        code=ExperimentHealthFindingCode.SECONDARY_SIGNIFICANCE,
        subcode=WITHIN_CHANCE,
        severity=ExperimentHealthFindingSeverity.INFO,
        title=(
            f"{_plural(len(significant_names), 'secondary metric')} {'is' if one_significant else 'are'} significant, "
            "and this could be chance"
        ),
        detail=" ".join(
            [
                f"{_names(significant_names)} {'shows' if one_significant else 'show'} as significant, but the "
                f'primary metric "{readout.primary.name}" doesn\'t.',
                "Every metric you track is another chance for a random difference to look real.",
                f"With the {secondary.method.capitalize()} method at a {_percentage(secondary.confidence_level):g}% "
                f"confidence level, about 1 in {round(1 / chance_per_comparison)} "
                f"{'results' if several_variants else 'metrics'} shows as significant by chance.",
                "The measured result in this experiment isn't strong enough to rule that out."
                if len(significant) == 1
                else "The measured results in this experiment aren't strong enough to rule that out.",
            ]
        ),
        evidence={
            "significant_metric_count": len(significant_names),
            "secondary_metric_count": metric_count,
            "comparison_count": len(compared),
            "confidence_level": _percentage(secondary.confidence_level),
            "adjusted_confidence_level": _percentage(1 - readout.adjusted_bar),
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


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _percentage(level: float) -> float:
    return round(100 * level, 1)
