import json
import tempfile
from collections.abc import Mapping, Sequence
from io import StringIO
from pathlib import Path
from typing import Any

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from parameterized import parameterized

from products.mcp_analytics.backend.agent_evals.comparison import (
    Comparison,
    GraderComparison,
    Interval,
    MismatchedScenarios,
    compare_reports,
    format_comparison,
)
from products.mcp_analytics.backend.agent_evals.grading import GradedReport, TrialGrade, Verdict

type TrialPassesByScenario = Mapping[str, Sequence[bool | None]]


def _report(
    results: TrialPassesByScenario,
    grader: str = "tool_errors",
    model: str = "model-a",
    effort: str | None = "low",
    grader_model: str = "deterministic",
    answered_by: str | None = None,
    tool_names: tuple[str, ...] = ("tool-a", "tool-b"),
    scenarios_digest: str = "digest-a",
    trials_per_scenario: int = 3,
    max_turns: int = 20,
    max_tokens: int = 1000,
) -> GradedReport:
    grades = tuple(
        TrialGrade(
            scenario_id=scenario_id,
            trial=trial,
            outcome="answered",
            verdicts=(Verdict(grader=grader, passed=passed, score=None, rationale="", model=answered_by),),
        )
        for scenario_id, passes in results.items()
        for trial, passed in enumerate(passes, start=1)
    )
    return GradedReport(
        server_origin="http://baseline.invalid",
        model=model,
        effort=effort,
        trials_per_scenario=trials_per_scenario,
        max_turns=max_turns,
        max_tokens=max_tokens,
        started_at="2000-01-01T00:00:00+00:00",
        tool_names=tool_names,
        scenarios_digest=scenarios_digest,
        run_digest="",
        grader_models={grader: grader_model},
        grades=grades,
    )


def _only(comparison: Comparison) -> GraderComparison:
    [grader] = comparison.graders
    return grader


class TestCompareReports(SimpleTestCase):
    @parameterized.expand(
        [
            ("identical_arms", dict.fromkeys("abcdef", (True, False)), dict.fromkeys("abcdef", (True, False)), 0.0, "no detectable difference"),
            ("every_scenario_improves_by_the_same_amount", dict.fromkeys("abcdef", (False,)), dict.fromkeys("abcdef", (True,)), 1.0, "better"),
            ("the_mirror_is_worse", dict.fromkeys("abcdef", (True,)), dict.fromkeys("abcdef", (False,)), -1.0, "worse"),
            ("five_scenarios_cannot_carry_a_verdict", dict.fromkeys("abcde", (False,)), dict.fromkeys("abcde", (True,)), 1.0, "too few scenarios"),
            ("one_scenario_cannot_carry_a_verdict", {"a": (False,)}, {"a": (True,)}, 1.0, "too few scenarios"),
        ]
    )  # fmt: skip
    def test_a_uniform_change_has_a_degenerate_interval(
        self,
        _name: str,
        baseline: TrialPassesByScenario,
        candidate: TrialPassesByScenario,
        difference: float,
        verdict: str,
    ) -> None:
        result = _only(compare_reports(_report(baseline), _report(candidate)))

        assert result.difference == difference
        assert result.interval == Interval(low=difference, high=difference)
        assert result.verdict == verdict

    def test_mixed_results_give_an_interval_that_straddles_zero(self) -> None:
        baseline = {"a": (False,), "b": (False,), "c": (False,), "d": (True,), "e": (True,), "f": (True,)}
        candidate = {"a": (True,), "b": (True,), "c": (True,), "d": (False,), "e": (False,), "f": (False,)}

        result = _only(compare_reports(_report(baseline), _report(candidate)))

        assert result.interval.low < 0 < result.interval.high
        assert result.verdict == "no detectable difference"
        assert (result.improved, result.regressed) == (("a", "b", "c"), ("d", "e", "f"))

    @parameterized.expand(
        [
            ("three_of_six", 6, 3, "too few changed scenarios"),
            ("five_of_forty", 40, 5, "too few changed scenarios"),
            ("six_of_forty", 40, 6, "better"),
        ]
    )
    def test_a_direction_needs_six_scenarios_that_changed(
        self, _name: str, scenarios: int, improved: int, verdict: str
    ) -> None:
        baseline = {f"s{n}": (False,) for n in range(scenarios)}
        candidate = {f"s{n}": (n < improved,) for n in range(scenarios)}

        result = _only(compare_reports(_report(baseline), _report(candidate)))

        assert result.interval.low > 0
        assert result.verdict == verdict

    def test_a_scenario_counts_once_however_many_trials_it_has(self) -> None:
        baseline = {"big": (False,) * 20, "x": (True,), "y": (True,), "z": (True,)}
        candidate = {"big": (True,) * 20, "x": (False,), "y": (False,), "z": (False,)}

        result = _only(compare_reports(_report(baseline), _report(candidate)))

        assert (result.baseline_rate, result.candidate_rate, result.difference) == (0.75, 0.25, -0.5)
        assert (result.improved, result.regressed) == (("big",), ("x", "y", "z"))

    @parameterized.expand(
        [
            ("ungraded_trials_stay_out_of_the_share", {"a": (True, None)}, {"a": (False, False)}, 1, 0, 1.0),
            ("a_scenario_ungraded_in_one_arm_is_left_out_and_counted", {"a": (True,), "b": (None,)}, {"a": (False,), "b": (True,)}, 1, 1, 1.0),
        ]
    )  # fmt: skip
    def test_verdicts_without_a_pass_are_not_graded(
        self,
        _name: str,
        baseline: TrialPassesByScenario,
        candidate: TrialPassesByScenario,
        scenarios: int,
        ungraded: int,
        baseline_rate: float,
    ) -> None:
        result = _only(compare_reports(_report(baseline), _report(candidate)))

        assert (result.scenarios, result.ungraded_scenarios, result.baseline_rate) == (
            scenarios,
            ungraded,
            baseline_rate,
        )

    @parameterized.expand(
        [
            ("only_in_the_baseline", {"a": (True,), "b": (True,)}, {"a": (True,)}, "Only in baseline: b. Only in candidate: none."),
            ("only_in_the_candidate", {"a": (True,)}, {"a": (True,), "c": (True,)}, "Only in baseline: none. Only in candidate: c."),
            ("in_both_directions", {"a": (True,), "b": (True,)}, {"a": (True,), "c": (True,)}, "Only in baseline: b. Only in candidate: c."),
        ]
    )  # fmt: skip
    def test_reports_over_different_scenarios_are_refused(
        self, _name: str, baseline: TrialPassesByScenario, candidate: TrialPassesByScenario, message: str
    ) -> None:
        with self.assertRaisesMessage(MismatchedScenarios, message):
            compare_reports(_report(baseline), _report(candidate))

    def test_a_grader_in_one_report_is_noted_and_the_shared_ones_are_compared(self) -> None:
        results = {"a": (True,)}
        baseline = _report(results, grader="tool_errors")
        candidate = _report(results, grader="judge")

        comparison = compare_reports(baseline, candidate)

        assert comparison.graders == ()
        assert comparison.notes == (
            "grader judge is only in the candidate report, so it is not compared",
            "grader tool_errors is only in the baseline report, so it is not compared",
        )

    def test_a_grader_that_graded_no_scenario_in_both_reports_is_noted(self) -> None:
        comparison = compare_reports(_report({"a": (True,), "b": (None,)}), _report({"a": (None,), "b": (True,)}))

        assert comparison.graders == ()
        assert comparison.notes == ("grader tool_errors graded no scenario in both reports, so it is not compared",)

    @parameterized.expand(
        [
            ("requested_by_different_names", ("judge-a", None), ("judge-b", None), "baseline judge-a, candidate judge-b"),
            ("one_alias_answered_by_two_models", ("alias", "judge-1"), ("alias", "judge-2"), "baseline judge-1, candidate judge-2"),
        ]
    )  # fmt: skip
    def test_a_grader_run_on_different_models_is_noted_and_not_compared(
        self, _name: str, baseline_models: tuple[str, str | None], candidate_models: tuple[str, str | None], models: str
    ) -> None:
        results = {"a": (True,)}
        baseline = _report(results, grader="judge", grader_model=baseline_models[0], answered_by=baseline_models[1])
        candidate = _report(results, grader="judge", grader_model=candidate_models[0], answered_by=candidate_models[1])

        comparison = compare_reports(baseline, candidate)

        assert comparison.graders == ()
        assert comparison.notes == (f"grader judge ran on different models ({models}), so it is not compared",)

    @parameterized.expand(
        [
            ("answered_by_the_same_model", "judge-1"),
            # Every candidate trial ran out of turns, which is the regression a comparison must still show.
            ("with_no_answer_in_one_arm", None),
        ]
    )
    def test_a_grader_requested_by_one_alias_is_compared(self, _name: str, candidate_answered_by: str | None) -> None:
        results = {"a": (True,)}
        baseline = _report(results, grader="judge", grader_model="alias", answered_by="judge-1")
        candidate = _report(results, grader="judge", grader_model="alias", answered_by=candidate_answered_by)

        comparison = compare_reports(baseline, candidate)

        assert _only(comparison).grader == "judge"
        assert comparison.notes == ()

    @parameterized.expand(
        [
            ("model", {"model": "model-b"}, "agent model differs: baseline model-a, candidate model-b"),
            ("effort", {"effort": None}, "agent effort differs: baseline low, candidate None"),
            ("trials", {"trials_per_scenario": 5}, "trials per scenario differs: baseline 3, candidate 5"),
            ("turn_limit", {"max_turns": 40}, "turn limit differs: baseline 20, candidate 40"),
            ("response_token_limit", {"max_tokens": 2000}, "response token limit differs: baseline 1000, candidate 2000"),
            ("tools", {"tool_names": ("tool-c", "tool-a")}, "offered tools differ. Only in baseline: tool-b. Only in candidate: tool-c."),
            ("scenario_definitions", {"scenarios_digest": "digest-b"}, "scenario definitions differ between the reports, so the two arms were given different tasks"),
        ]
    )  # fmt: skip
    def test_a_different_agent_setup_is_a_note_not_an_error(
        self, _name: str, candidate_setup: dict[str, Any], note: str
    ) -> None:
        results = {"a": (True,)}

        comparison = compare_reports(_report(results), _report(results, **candidate_setup))

        assert comparison.notes == (note,)

    def test_the_seed_fixes_the_interval(self) -> None:
        baseline = _report(dict.fromkeys("abcdefg", (False,)))
        candidate = _report({s: (s in "abc",) for s in "abcdefg"})

        def interval(seed: int) -> Interval:
            return _only(compare_reports(baseline, candidate, resamples=50, seed=seed)).interval

        assert interval(1) == interval(1)
        assert interval(1) != interval(2)


class TestFormatComparison(SimpleTestCase):
    def test_one_block_per_grader_in_percentages_and_points(self) -> None:
        comparison = Comparison(
            graders=(
                GraderComparison(
                    grader="tool_errors", scenarios=40, ungraded_scenarios=2, baseline_rate=0.617, candidate_rate=0.742,
                    difference=0.125, interval=Interval(low=0.031, high=0.219), verdict="better", improved=("a", "b"), regressed=(),
                ),
                GraderComparison(
                    grader="judge", scenarios=40, ungraded_scenarios=0, baseline_rate=0.5, candidate_rate=0.4,
                    difference=-0.1, interval=Interval(low=-0.25, high=0.0), verdict="no detectable difference", improved=(), regressed=("x",),
                ),
            ),
            notes=("agent model differs: baseline m1, candidate m2",),
        )  # fmt: skip

        assert format_comparison(comparison) == (
            "tool_errors: 61.7% -> 74.2% (+12.5 points, 95% interval +3.1 to +21.9) over 40 scenarios: better\n"
            "  improved (2): a, b\n"
            "  regressed (0): none\n"
            "  left out, ungraded in at least one report: 2 scenarios\n"
            "judge: 50.0% -> 40.0% (-10.0 points, 95% interval -25.0 to +0.0) over 40 scenarios: no detectable difference\n"
            "  improved (0): none\n"
            "  regressed (1): x\n"
            "note: agent model differs: baseline m1, candidate m2"
        )


class TestCompareCommand(SimpleTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def _write(self, name: str, report: GradedReport) -> Path:
        path = self.directory / name
        path.write_text(json.dumps(report.to_dict()))
        return path

    def _run(self, baseline: Path, candidate: Path, out: Path | None = None) -> str:
        stdout = StringIO()
        call_command("compare_mcp_evals", baseline=baseline, candidate=candidate, out=out, stdout=stdout)
        return stdout.getvalue()

    def test_compares_two_graded_reports_from_disk_and_writes_json(self) -> None:
        baseline = self._write("base.json", _report(dict.fromkeys("abcdef", (False,))))
        candidate = self._write("cand.json", _report(dict.fromkeys("abcdef", (True,))))
        out = self.directory / "nested" / "comparison.json"

        printed = self._run(baseline, candidate, out)

        assert printed.splitlines()[0] == (
            "tool_errors: 0.0% -> 100.0% (+100.0 points, 95% interval +100.0 to +100.0) over 6 scenarios: better"
        )
        written = json.loads(out.read_text())
        assert [(g["grader"], g["verdict"], g["improved"]) for g in written["graders"]] == [
            ("tool_errors", "better", list("abcdef"))
        ]

    @parameterized.expand(
        [
            ("different_scenarios", _report({"a": (True,), "b": (True,)}), "Only in candidate: b"),
            ("not_a_graded_report", None, "is not a grade_mcp_evals report"),
        ]
    )
    def test_bad_input_fails_with_a_message(self, _name: str, candidate: GradedReport | None, message: str) -> None:
        baseline = self._write("base.json", _report({"a": (True,)}))
        if candidate:
            candidate_path = self._write("cand.json", candidate)
        else:
            candidate_path = self.directory / "run.json"
            candidate_path.write_text('{"trials": []}')

        with self.assertRaisesMessage(CommandError, message):
            self._run(baseline, candidate_path)

    def test_out_may_not_overwrite_a_report_being_compared(self) -> None:
        baseline = self._write("base.json", _report({"a": (True,)}))

        with self.assertRaisesMessage(CommandError, "--out would overwrite a report being compared"):
            self._run(baseline, self._write("cand.json", _report({"a": (True,)})), out=baseline)

    def test_out_may_not_overwrite_a_report_through_a_hard_link(self) -> None:
        baseline = self._write("base.json", _report({"a": (True,)}))
        link = self.directory / "link.json"
        link.hardlink_to(baseline)

        with self.assertRaisesMessage(CommandError, "--out would overwrite a report being compared"):
            self._run(baseline, self._write("cand.json", _report({"a": (True,)})), out=link)

    def test_a_missing_report_fails_with_a_message(self) -> None:
        with self.assertRaisesMessage(CommandError, "cannot read"):
            self._run(self.directory / "gone.json", self._write("cand.json", _report({"a": (True,)})))
