import random
import statistics
from collections.abc import Sequence
from typing import Literal

from posthog.dataclasses import frozen

from products.mcp_analytics.backend.agent_evals.grading import GradedReport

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

type Direction = Literal[
    "better", "worse", "no detectable difference", "too few scenarios", "too few changed scenarios"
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
class Comparison:
    graders: tuple[GraderComparison, ...]
    notes: tuple[str, ...]


def compare_reports(
    baseline: GradedReport, candidate: GradedReport, *, resamples: int = DEFAULT_RESAMPLES, seed: int = DEFAULT_SEED
) -> Comparison:
    """Per grader, whether the candidate's pass rate differs from the baseline's, with the scenario as the unit.

    Trials of one scenario are correlated, so each scenario counts once, as the share of its graded
    trials that passed. The interval is a paired bootstrap over scenarios.
    """
    scenario_ids = _scenario_ids(baseline, candidate)
    notes: list[str] = []
    comparisons: list[GraderComparison] = []
    for name in baseline.grader_models.keys() | candidate.grader_models.keys():
        if name not in baseline.grader_models or name not in candidate.grader_models:
            arm = "baseline" if name in baseline.grader_models else "candidate"
            notes.append(f"grader {name} is only in the {arm} report, so it is not compared")
            continue
        baseline_models, candidate_models = _grader_models(baseline, candidate, name)
        if baseline_models != candidate_models:
            notes.append(
                f"grader {name} ran on different models (baseline {', '.join(sorted(baseline_models))}, "
                f"candidate {', '.join(sorted(candidate_models))}), so it is not compared"
            )
            continue
        before, after = _pass_shares(baseline, name), _pass_shares(candidate, name)
        compared = sorted(before.keys() & after.keys())
        if not compared:
            notes.append(f"grader {name} graded no scenario in both reports, so it is not compared")
            continue
        comparisons.append(
            _compare_grader(name, before, after, compared, len(scenario_ids) - len(compared), resamples, seed)
        )
    for field, label in AGENT_SETUP.items():
        before_setup, after_setup = getattr(baseline, field), getattr(candidate, field)
        if before_setup != after_setup:
            notes.append(f"{label} differs: baseline {before_setup}, candidate {after_setup}")
    if baseline.scenarios_digest != candidate.scenarios_digest:
        notes.append("scenario definitions differ between the reports, so the two arms were given different tasks")
    if set(baseline.tool_names) != set(candidate.tool_names):
        notes.append(f"offered tools differ. {_only_in_one(set(baseline.tool_names), set(candidate.tool_names))}")
    return Comparison(graders=tuple(sorted(comparisons, key=lambda c: c.grader)), notes=tuple(sorted(notes)))


def _scenario_ids(baseline: GradedReport, candidate: GradedReport) -> set[str]:
    before = {grade.scenario_id for grade in baseline.grades}
    after = {grade.scenario_id for grade in candidate.grades}
    if before != after:
        raise MismatchedScenarios(f"the reports cover different scenarios. {_only_in_one(before, after)}")
    return before


def _grader_models(baseline: GradedReport, candidate: GradedReport, grader: str) -> tuple[set[str], set[str]]:
    """The models that graded each arm.

    A requested name can be an alias that resolves to another model on another day, so the models
    that answered decide when both arms have them. An arm has none when no trial reached the grader.
    """
    answered = _answered_by(baseline, grader), _answered_by(candidate, grader)
    if all(answered):
        return answered
    return {baseline.grader_models[grader]}, {candidate.grader_models[grader]}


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


def _verdict(interval: Interval, scenarios: int, changed: int) -> Direction:
    if scenarios < MIN_SCENARIOS_FOR_VERDICT:
        return "too few scenarios"
    if interval.low <= 0 <= interval.high:
        return "no detectable difference"
    # Unchanged scenarios narrow the interval without adding evidence of a direction.
    if changed < MIN_SCENARIOS_FOR_VERDICT:
        return "too few changed scenarios"
    return "better" if interval.low > 0 else "worse"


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
    lines.extend(f"note: {note}" for note in comparison.notes)
    return "\n".join(lines)


def _points(share: float) -> str:
    # Adding 0.0 turns a rounded -0.0 into 0.0, so no-change never prints a sign.
    return f"{round(share * 100, 1) + 0.0:+.1f}"
