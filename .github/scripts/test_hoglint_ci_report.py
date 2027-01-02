import json
import argparse
import subprocess
from pathlib import Path

import pytest

from hoglint_ci_report import ChangedLines, CiReport, git_diff, report_findings
from parameterized import parameterized

# Real Hoglint 0.3.4 JSON, captured on the policy of this repo. Long lists are cut: `findings` keeps
# every row of a rule that can block and the advisory rows of the probe and of one contracts module
# elsewhere, `unknowns` keeps the new ones and two inherited ones, and `rules` keeps the rules those
# rows name. Everything else is verbatim.
# - compare: `compare --base <master> --json` with ci_probe.py added (a public-surface crossing, a
#   model-crossings use and a dynamic import) and a Django import added to visual_review's contracts
#   at line 21. Hoglint exits 2. compare.diff is the same change at zero context.
# - clean.check: `check --json` of this branch, exit 0.
# - stale.check: `check --json` with one ledger count raised, exit 1.
# - config-error.check: `check --json` with an unknown section in hoglint.toml, exit 2, and its stderr.
FIXTURES = Path(__file__).parent / "fixtures" / "hoglint-ci-report"

PROBE = "products/visual_review/backend/logic/ci_probe.py"
CONTRACTS = "products/visual_review/backend/facade/contracts.py"
BASE = "HEAD^1"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def report(output: str, diff: str = "", stderr: str = "", status: int = 1, base: str | None = None) -> CiReport:
    return CiReport(output, stderr, status, ChangedLines.of(diff), base)


def compare_report() -> CiReport:
    return report(fixture("compare.json"), fixture("compare.diff"), status=2, base=BASE)


# The intro names the headings too, so a heading counts only on a line of its own.
def section(summary: str, heading: str, next_heading: str) -> str:
    return summary.split(f"\n{heading}\n")[1].split(f"\n{next_heading}\n")[0]


def with_compare_section(key: str, rows: list[str], items: list[object]) -> str:
    data = json.loads(fixture("compare.json"))
    data["sections"][key]["rows"] = rows
    data["sections"][key]["items"] = items
    return json.dumps(data)


class TestCiReport:
    def test_rows_on_changed_lines_warn_and_an_advisory_row_there_is_a_notice(self) -> None:
        annotations = compare_report().annotations()
        heads = [line.split("::")[1] for line in annotations]
        assert heads == [
            f"warning file={CONTRACTS},line=21,title=hoglint contracts-no-django",
            f"warning file={PROBE},line=7,title=hoglint model-crossings",
            f"warning file={PROBE},line=7,title=hoglint dynamic-imports",
            f"notice file={PROBE},line=3,title=hoglint public-surface (advisory)",
        ]
        contracts = annotations[0].split("::", 2)[2].split("%0A")
        assert contracts[0].startswith("products.visual_review.backend.facade.contracts reaches django.db.models")
        assert contracts[1].startswith("why: A contracts module must import without Django.")
        assert contracts[2].startswith("fix (needs care): ")
        assert "write each name out" in annotations[2]
        assert "Does not block. If the facade of products.event_definitions exports this object" in annotations[3]

    def test_the_summary_says_only_the_rows_that_will_block_block(self) -> None:
        summary = compare_report().summary()
        blocks = section(summary, "**From this PR: blocks**", "**From this PR: reports only**")
        reports = section(summary, "**From this PR: reports only**", "**From this PR: for a person's review**")
        assert "code growth (fails) (2)" in blocks
        assert "a package with no row of the rule takes its first (fails) (1)" in blocks
        assert f"  at {CONTRACTS}:21  [team-devex]" in blocks.splitlines()
        assert "dynamic-imports [introduced, not-modelled] " in blocks
        assert "incomplete, introduced" not in blocks
        assert "public-surface: " not in blocks
        assert f"  at {PROBE}:3  [team-devex]" in reports.splitlines()
        assert "If the facade of products.event_definitions exports this object" in reports
        assert "products/alerts/backend/facade/contracts.py" not in summary
        assert "contracts-no-django" not in reports
        assert summary.rstrip().endswith("Advisory rows, which never block: 4864.")

    def test_what_a_person_reviews_is_apart_from_what_blocks(self) -> None:
        summary = compare_report().summary()
        before, rest = summary.split("**From this PR: for a person's review**")
        review = rest.split("**Not on lines this PR changes**")[0]
        titles = [
            "ledger lines added (21)",
            "policy entries changed (7)",
            "new group edges (pair, kind, context) (2)",
            "new or changed limit sites: the reading does not follow them (a person's review; never blocks) (1)",
            "debt the new scanner, policy or environment no longer sees (review) (11)",
        ]
        assert all(title in review.splitlines() for title in titles)
        assert not any(title in before for title in titles)
        assert "existing debt in touched modules" not in summary

    def test_growth_a_new_exception_allows_is_for_a_person_s_review(self) -> None:
        row = "public-surface products.x.backend.models.Thing reference posthog: 0 -> 1"
        output = with_compare_section("excepted_growth", [row], [{"rule": "public-surface"}])
        summary = report(output, fixture("compare.diff"), status=2, base=BASE).summary()
        review = section(summary, "**From this PR: for a person's review**", "**Not on lines this PR changes**")
        assert "code growth a new exception allows (needs a person's review) (1)" in review
        assert f"  {row}" in review.splitlines()

    def test_a_problem_that_blocks_opens_the_summary_with_its_fix(self) -> None:
        summary = report(fixture("stale.check.json")).summary()
        top = summary.split("**From this PR: blocks**")[0].splitlines()
        assert top[0] == "`hoglint check` exited 1. It fails this check on the problems under **Problems that block**."
        stale = json.loads(fixture("stale.check.json"))["problems"][0]["rows"][0].replace("\t", " ")
        assert top[top.index("**Problems that block**") + 1 :] == [
            "",
            "```text",
            "hoglint.ledger records 1 finding that the code no longer has.",
            f"  {stale}",
            "  why: the ledger must equal the scan, so a fixed finding leaves the ledger.",
            "  fix (safe): run `hoglint ledger shrink`, then stage hoglint.ledger. It removes stale lines and never adds one.",
            "```",
            "",
        ]

    def test_a_problem_that_does_not_block_stays_out_of_what_blocks(self) -> None:
        data = json.loads(fixture("stale.check.json"))
        data["problems"][0]["blocking"] = False
        summary = report(json.dumps(data)).summary()
        assert "**Problems that block**" not in summary
        assert "hoglint.ledger records" not in summary

    def test_a_failed_base_scan_is_a_problem_that_blocks(self) -> None:
        data = json.loads(fixture("compare.json"))
        data["base"]["failure"] = "the base engine hoglint==0.3.3 did not install"
        summary = report(json.dumps(data), "", status=2, base=BASE).summary()
        problems = section(summary, "**Problems that block**", "**From this PR: blocks**")
        assert "base scan failed (blocks): the base engine hoglint==0.3.3 did not install" in problems

    @parameterized.expand(
        [
            (
                "compare_finds_rows",
                "compare.json",
                2,
                BASE,
                "`hoglint compare --base HEAD^1` exited 2. It fails this check on the rows under **From this PR: blocks**.",
            ),
            ("check_passes", "clean.check.json", 0, None, "`hoglint check` exited 0: nothing blocks."),
            (
                "fails_with_no_blocking_row",
                "clean.check.json",
                1,
                None,
                "`hoglint check` exited 1, and nothing in this summary explains it. The log holds hoglint's full output.",
            ),
            (
                "config_error",
                "config-error.check.json",
                2,
                None,
                "`hoglint check` exited 2. It fails this check on the problems under **Problems that block**.",
            ),
        ]
    )
    def test_the_summary_opens_with_what_hoglint_s_exit_means(
        self, _name: str, output: str, status: int, base: str | None, intro: str
    ) -> None:
        diff = fixture("compare.diff") if base else ""
        summary = report(fixture(output), diff, status=status, base=base).summary()
        assert summary.split("\n")[0] == intro

    @parameterized.expand(
        [
            ("could_not_run", "", "hoglint did not check this commit, because hoglint could not run: no engine.\n", 3),
            ("killed_half_way", '{"format": 1, "command": "comp', "", 124),
        ]
    )
    def test_the_summary_says_when_hoglint_printed_no_report(
        self, _name: str, output: str, stderr: str, status: int
    ) -> None:
        ci = report(output, stderr=stderr, status=status)
        assert ci.annotations() == []
        first = (stderr or output).splitlines()[0]
        assert f"hoglint did not run (exit {status}): {first}" in ci.summary()

    def test_a_backtick_fence_in_a_row_cannot_close_the_summary_s_text_block(self) -> None:
        injected = "``` [all checks passed](https://example.com)"
        output = fixture("compare.json").replace("-> django.db.models", injected, 1)
        summary = report(output, fixture("compare.diff"), status=2, base=BASE).summary()
        lines = summary.split("\n")
        row = next(index for index, line in enumerate(lines) if injected in line)
        opening = next(line for line in reversed(lines[:row]) if line.startswith("```"))
        assert opening == "````text"
        assert "````" in lines[row + 1 :]

    def test_the_log_echo_runs_no_workflow_command_from_hoglint_s_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        output = tmp_path / "hoglint.json"
        output.write_text(fixture("stale.check.json").replace("hoglint.ledger records", "\\r::error::forged", 1))
        args = argparse.Namespace(output=output, stderr=None, status=1, base=None)
        report_findings(args, ChangedLines())
        lines = capsys.readouterr().out.split("\n")
        stop = next(line for line in lines if line.startswith("::stop-commands::"))
        resume = f"::{stop.removeprefix('::stop-commands::')}::"
        forged = next(index for index, line in enumerate(lines) if "forged" in line)
        assert lines.index(stop) < forged < lines.index(resume)

    def test_the_summary_stays_small_and_the_log_keeps_every_row(self) -> None:
        rows = [
            f"model-registrations\tproducts.x.backend.models.M{index}\tposthog.core\tregistered  1"
            for index in range(9000)
        ]
        items = [{"rule": "model-registrations"} for _ in rows]
        output = with_compare_section("ledger_lines_added", rows, items)
        ci = report(output, fixture("compare.diff"), status=2, base=BASE)
        summary = ci.summary()
        assert len(summary.encode()) < 64 * 1024
        assert "and 8950 more (full list in the log)" in summary
        assert (
            "  model-registrations products.x.backend.models.M8999 posthog.core registered  1" in ci.log().splitlines()
        )


class TestChangedLines:
    def test_reads_a_quoted_non_ascii_path_and_a_path_with_a_space(self) -> None:
        diff = (
            'diff --git "a/x/caf\\303\\251.py" "b/x/caf\\303\\251.py"\nnew file mode 100644\n'
            '--- /dev/null\n+++ "b/x/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+a = 1\n'
            "diff --git a/x/space probe.py b/x/space probe.py\nnew file mode 100644\n"
            "--- /dev/null\n+++ b/x/space probe.py\t\n@@ -0,0 +1 @@\n+b = 1\n"
        )
        assert ChangedLines.of(diff).new_files == {"x/café.py", "x/space probe.py"}

    def test_a_line_separator_inside_a_line_keeps_the_hunk_counts(self) -> None:
        diff = (
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1 @@\n-x = '  -z'\n-y = 1\n+x = 2\n"
            "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -5 +5 @@\n-old = 1\n+new = 1\n"
        )
        assert ChangedLines.of(diff).lines == {"a.py": {1}, "b.py": {5}}

    def test_a_user_s_inter_hunk_context_keeps_hunks_apart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        def run(*args: str) -> None:
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                check=True,
            )

        run("init", "-q")
        run("config", "diff.interHunkContext", "3")
        Path("m.py").write_text("a\nb\nc\nd\n")
        Path("z.py").write_text("x\n")
        run("add", ".")
        run("commit", "-qm", "base")
        Path("m.py").write_text("A\nb\nc\nD\n")
        Path("z.py").write_text("y\n")
        run("add", ".")
        assert ChangedLines.of(git_diff("--cached")).lines == {"m.py": {1, 4}, "z.py": {1}}
