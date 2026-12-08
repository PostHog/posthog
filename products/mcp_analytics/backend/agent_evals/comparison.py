import random
import statistics
from collections.abc import Sequence
from typing import Literal

from posthog.dataclasses import frozen

from products.mcp_analytics.backend.agent_evals.grading import GradedReport, TrialCost

DEFAULT_RESAMPLES = 10_000
DEFAULT_SEED = 0
INTERVAL_TAIL = 0.025
# With fewer scenarios that changed, a sign test cannot reach 5%, even when every one moves the same way.
MIN_SCENARIOS_FOR_VERDICT = 6
# What the agent was given besides the server. A difference in any of these can move a pass rate by itself.
AGENT_SETUP = {
    "model": "agent model",
    "effort": "agent effort",
    "trials_per_scenario": "trials per scenario",
    "max_turns": "turn limit",
    "max_tokens": "response token limit",
}

# Less of any of these means the agent needed less to finish, which is not a better answer,
# so a cost moves "lower" or "higher".
COST_MEASURES = {
    "turns": "turns",
    "tool_calls": "tool calls",
    "failed_tool_calls": "failed tool calls",
    "input_tokens": "input tokens",
    "output_tokens": "output tokens",
}

type Direction = Literal[
    "better",
    "worse",
    "lower",
    "higher",
    "no detectable difference",
    "too few scenarios",
    "too few changed scenarios",
]


class MismatchedScenarios(ValueError):
    pass


@frozen
class Interval:
    low: float
    high: float


@frozen
class GraderComparison:
    grader: str
    scenarios: int
    ungraded_scenarios: int
    baseline_rate: float
    candidate_rate: float
    difference: float
    interval: Interval
    verdict: Direction
    improved: tuple[str, ...]
    regressed: tuple[str, ...]


@frozen
class CostComparison:
    measure: str
    scenarios: int
    baseline: float
    candidate: float
    difference: float
    interval: Interval
    verdict: Direction


@frozen
class Comparison:
    graders: tuple[GraderComparison, ...]
    costs: tuple[CostComparison, ...]
    notes: tuple[str, ...]


def compare_reports(
    baseline: GradedReport, candidate: GradedReport, *, resamples: int = DEFAULT_RESAMPLES, seed: int = DEFAULT_SEED
) -> Comparison:
    """Whether the candidate's pass rate per grader, and its cost per trial, differ from the baseline's.

    Trials of one scenario are correlated, so each scenario counts once: as the share of its graded
    trials that passed, and as the mean cost of its trials. The interval is a paired bootstrap over scenarios.
    """
    scenario_ids = _scenario_ids(baseline, candidate)
    notes: list[str] = []
    comparisons: list[GraderComparison] = []
    for name in baseline.grader_models.keys() | candidate.grader_models.keys():
        if name not in baseline.grader_models or name not in candidate.grader_models:
            arm = "baseline" if name in baseline.grader_models else "candidate"
            notes.append(f"grader {name} is only in the {arm} report, so it is not compared")
            continue
        if mismatch := _grader_model_mismatch(baseline, candidate, name):
            notes.append(f"grader {name} ran on different models ({mismatch}), so it is not compared")
            continue
        before, after = _pass_shares(baseline, name), _pass_shares(candidate, name)
        compared = sorted(before.keys() & after.keys())
        if not compared:
            notes.append(f"grader {name} graded no scenario in both reports, so it is not compared")
            continue
        comparisons.append(
            _compare_grader(name, before, after, compared, len(scenario_ids) - len(compared), resamples, seed)
        )
    costs = _compare_costs(baseline, candidate, resamples, seed)
    costed = costs[0].scenarios if costs else 0
    if costed < len(scenario_ids):
        notes.append(
            f"cost is compared over {costed} of {len(scenario_ids)} scenarios, the ones with a trial cost in both "
            "reports. A trial has no cost when its run broke, or when its report was graded before costs were recorded."
        )
    for field, label in AGENT_SETUP.items():
        before_setup, after_setup = getattr(baseline, field), getattr(candidate, field)
        if before_setup != after_setup:
            notes.append(f"{label} differs: baseline {before_setup}, candidate {after_setup}")
    if baseline.scenarios_digest != candidate.scenarios_digest:
        notes.append("scenario definitions differ between the reports, so the two arms were given different tasks")
    if set(baseline.tool_names) != set(candidate.tool_names):
        notes.append(f"offered tools differ. {_only_in_one(set(baseline.tool_names), set(candidate.tool_names))}")
    return Comparison(
        graders=tuple(sorted(comparisons, key=lambda c: c.grader)), costs=costs, notes=tuple(sorted(notes))
    )


def _scenario_ids(baseline: GradedReport, candidate: GradedReport) -> set[str]:
    before = {grade.scenario_id for grade in baseline.grades}
    after = {grade.scenario_id for grade in candidate.grades}
    if before != after:
        raise MismatchedScenarios(f"the reports cover different scenarios. {_only_in_one(before, after)}")
    return before


def _grader_model_mismatch(baseline: GradedReport, candidate: GradedReport, grader: str) -> str | None:
    """The models that graded each arm when they differ, and None when they match.

    A requested name can be an alias that resolves to another model on another day, so the models
    that answered decide when both arms have them. An arm has none when no trial reached the grader.
    """
    before, after = _answered_by(baseline, grader), _answered_by(candidate, grader)
    if not (before and after):
        before, after = {baseline.grader_models[grader]}, {candidate.grader_models[grader]}
    if before == after:
        return None
    return f"baseline {', '.join(sorted(before))}, candidate {', '.join(sorted(after))}"


def _answered_by(report: GradedReport, grader: str) -> set[str]:
    return {v.model for grade in report.grades for v in grade.verdicts if v.grader == grader and v.model}


def _only_in_one(baseline: set[str], candidate: set[str]) -> str:
    return (
        f"Only in baseline: {', '.join(sorted(baseline - candidate)) or 'none'}. "
        f"Only in candidate: {', '.join(sorted(candidate - baseline)) or 'none'}."
    )


def _pass_shares(report: GradedReport, grader: str) -> dict[str, float]:
    passes: dict[str, list[bool]] = {}
    for grade in report.grades:
        for verdict in grade.verdicts:
            if verdict.grader == grader and verdict.passed is not None:
                passes.setdefault(grade.scenario_id, []).append(verdict.passed)
    return {scenario_id: sum(results) / len(results) for scenario_id, results in passes.items()}


def _compare_grader(
    name: str,
    before: dict[str, float],
    after: dict[str, float],
    compared: list[str],
    ungraded: int,
    resamples: int,
    seed: int,
) -> GraderComparison:
    differences = [after[scenario_id] - before[scenario_id] for scenario_id in compared]
    interval = _bootstrap_interval(differences, resamples, seed)
    improved = tuple(s for s, d in zip(compared, differences, strict=True) if d > 0)
    regressed = tuple(s for s, d in zip(compared, differences, strict=True) if d < 0)
    return GraderComparison(
        grader=name,
        scenarios=len(compared),
        ungraded_scenarios=ungraded,
        baseline_rate=statistics.fmean(before[scenario_id] for scenario_id in compared),
        candidate_rate=statistics.fmean(after[scenario_id] for scenario_id in compared),
        difference=statistics.fmean(differences),
        interval=interval,
        verdict=_verdict(interval, len(compared), len(improved) + len(regressed)),
        improved=improved,
        regressed=regressed,
    )


def _compare_costs(
    baseline: GradedReport, candidate: GradedReport, resamples: int, seed: int
) -> tuple[CostComparison, ...]:
    before, after = _mean_costs(baseline), _mean_costs(candidate)
    compared = sorted(before.keys() & after.keys())
    if not compared:
        return ()
    costs: list[CostComparison] = []
    for field, label in COST_MEASURES.items():
        differences = [after[scenario_id][field] - before[scenario_id][field] for scenario_id in compared]
        interval = _bootstrap_interval(differences, resamples, seed)
        costs.append(
            CostComparison(
                measure=label,
                scenarios=len(compared),
                baseline=statistics.fmean(before[scenario_id][field] for scenario_id in compared),
                candidate=statistics.fmean(after[scenario_id][field] for scenario_id in compared),
                difference=statistics.fmean(differences),
                interval=interval,
                verdict=_verdict(
                    interval, len(compared), sum(1 for d in differences if d), rose="higher", fell="lower"
                ),
            )
        )
    return tuple(costs)


def _mean_costs(report: GradedReport) -> dict[str, dict[str, float]]:
    spent: dict[str, list[TrialCost]] = {}
    for grade in report.grades:
        if grade.cost is not None:
            spent.setdefault(grade.scenario_id, []).append(grade.cost)
    return {
        scenario_id: {field: statistics.fmean(getattr(cost, field) for cost in costs) for field in COST_MEASURES}
        for scenario_id, costs in spent.items()
    }


def _verdict(
    interval: Interval, scenarios: int, changed: int, rose: Direction = "better", fell: Direction = "worse"
) -> Direction:
    if scenarios < MIN_SCENARIOS_FOR_VERDICT:
        return "too few scenarios"
    if interval.low <= 0 <= interval.high:
        return "no detectable difference"
    # Unchanged scenarios narrow the interval without adding evidence of a direction.
    if changed < MIN_SCENARIOS_FOR_VERDICT:
        return "too few changed scenarios"
    return rose if interval.low > 0 else fell


def _bootstrap_interval(differences: Sequence[float], resamples: int, seed: int) -> Interval:
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(differences, k=len(differences))) for _ in range(resamples))
    last = len(means) - 1
    return Interval(low=means[round(INTERVAL_TAIL * last)], high=means[round((1 - INTERVAL_TAIL) * last)])


def format_comparison(comparison: Comparison) -> str:
    lines: list[str] = []
    for grader in comparison.graders:
        lines.append(
            f"{grader.grader}: {grader.baseline_rate:.1%} -> {grader.candidate_rate:.1%} "
            f"({_points(grader.difference)} points, "
            f"95% interval {_points(grader.interval.low)} to {_points(grader.interval.high)}) "
            f"over {grader.scenarios} scenarios: {grader.verdict}"
        )
        lines.append(f"  improved ({len(grader.improved)}): {', '.join(grader.improved) or 'none'}")
        lines.append(f"  regressed ({len(grader.regressed)}): {', '.join(grader.regressed) or 'none'}")
        if grader.ungraded_scenarios:
            lines.append(f"  left out, ungraded in at least one report: {grader.ungraded_scenarios} scenarios")
    for cost in comparison.costs:
        lines.append(
            f"{cost.measure} per trial: {cost.baseline:,.1f} -> {cost.candidate:,.1f} "
            f"({_signed(cost.difference)}, "
            f"95% interval {_signed(cost.interval.low)} to {_signed(cost.interval.high)}) "
            f"over {cost.scenarios} scenarios: {cost.verdict}"
        )
    lines.extend(f"note: {note}" for note in comparison.notes)
    return "\n".join(lines)


def _points(share: float) -> str:
    return _signed(share * 100)


def _signed(value: float) -> str:
    # Adding 0.0 turns a rounded -0.0 into 0.0, so no-change never prints a sign.
    return f"{round(value, 1) + 0.0:+,.1f}"
