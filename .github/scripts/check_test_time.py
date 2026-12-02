#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["defusedxml~=0.7"]
# ///
"""Name the new pytest tests that make a pull request's CI slower, for the CI report.

A test counts as new when its function exists at head and not at base. A function that
leaves one place and arrives in another with the same name or body is a move, and an
in-place rename that keeps most of the body is an edit, so neither counts. Each new
function is timed from the JUnit reports of the pull request's own run, all its cases
summed. Removed functions are credited with their master duration.

Existing tests are never compared against base, because the run-to-run noise summed over
the whole suite is larger than the time one pull request adds.

Usage:
  check_test_time.py --base <rev> --head <rev> --junit-dir <dir> [--durations .test_durations] --out <section.json>
"""

from __future__ import annotations

import re
import ast
import json
import argparse
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from statistics import median

from defusedxml import ElementTree

WARN_SECONDS = 10.0
LISTED = 5
RENAME_SIMILARITY = 0.8
TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
# These legs rerun tests the default leg already timed, so counting them would double a test's time.
REPEATED_LEGS = ("-poe-", "-json-targets-", "-compat-")
COST_LADDER = "https://github.com/PostHog/posthog/blob/master/.agents/skills/writing-tests/SKILL.md#if-you-write-it-weight-it-down-the-cost-ladder"


@dataclass(frozen=True)
class PytestFunction:
    path: str
    qualname: str
    body: str

    @property
    def name(self) -> str:
        return self.qualname.rpartition("::")[2]


@dataclass(frozen=True)
class TimedTest:
    function: PytestFunction
    cases: int
    seconds: float


Cases = dict[str, list[tuple[str, str, float]]]


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True).stdout


def test_functions(source: str, path: str) -> list[PytestFunction]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[PytestFunction] = []

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}::")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test"):
                body_source = ast.unparse(ast.Module(body=node.body, type_ignores=[]))
                found.append(PytestFunction(path, f"{prefix}{node.name}", body_source))

    visit(tree.body, "")
    return found


def is_same_test(added: PytestFunction, removed: PytestFunction) -> bool:
    if added.name == removed.name or added.body == removed.body:
        return True
    if added.path != removed.path:
        return False
    matcher = SequenceMatcher(None, added.body, removed.body)
    return matcher.quick_ratio() >= RENAME_SIMILARITY and matcher.ratio() >= RENAME_SIMILARITY


def changed_test_functions(repo: str, base: str, head: str) -> tuple[list[PytestFunction], list[PytestFunction]]:
    added: list[PytestFunction] = []
    removed: list[PytestFunction] = []
    for line in git(repo, "diff", "--name-status", "--no-renames", base, head).splitlines():
        status, path = line.split("\t", 1)
        if not TEST_FILE.search(path):
            continue
        before = (
            {} if status == "A" else {f.qualname: f for f in test_functions(git(repo, "show", f"{base}:{path}"), path)}
        )
        after = (
            {} if status == "D" else {f.qualname: f for f in test_functions(git(repo, "show", f"{head}:{path}"), path)}
        )
        added += [f for name, f in after.items() if name not in before]
        removed += [f for name, f in before.items() if name not in after]
    pairs = [(a, r) for a in added for r in removed if is_same_test(a, r)]
    moved_in = {id(a) for a, _ in pairs}
    moved_out = {id(r) for _, r in pairs}
    return [a for a in added if id(a) not in moved_in], [r for r in removed if id(r) not in moved_out]


def junit_cases(junit_dir: Path) -> Cases:
    """Call time of every case that ran, by file.

    The first case a report runs from a file pays one-time warm-up, such as URL conf and admin
    imports or the first ClickHouse query, so it is capped at the median of the file's other cases
    in that report. A file with one case that runs first in its report is capped at the report's
    median instead.
    """
    cases: Cases = defaultdict(list)
    for report in junit_dir.rglob("junit-*.xml"):
        if any(leg in str(report) for leg in REPEATED_LEGS):
            continue
        in_report: Cases = defaultdict(list)
        for case in ElementTree.parse(report).iter("testcase"):
            if case.find("skipped") is None:
                cls = case.get("classname", "").rsplit(".", 1)[-1]
                in_report[case.get("file", "")].append((cls, case.get("name", ""), float(case.get("time") or 0)))
        first_path = next(iter(in_report), None)
        for path, ran in in_report.items():
            if len(ran) > 1:
                peers = [t for _, _, t in ran[1:]]
            elif path == first_path:
                peers = [t for other, rest in in_report.items() if other != path for _, _, t in rest]
            else:
                peers = []
            if peers:
                cls, name, seconds = ran[0]
                ran[0] = (cls, name, min(seconds, median(peers)))
            cases[path] += ran
    return cases


def case_pattern(name: str) -> re.Pattern[str]:
    # pytest ids end in "[...]"; parameterized.expand appends "_<index>" and an optional "_<label>".
    return re.compile(re.escape(name) + r"(\[.*\]|_\d+(_.*)?)?$", re.S)


def timed(function: PytestFunction, cases: Cases) -> TimedTest | None:
    cls = function.qualname.rpartition("::")[0].rpartition("::")[2]
    pattern = case_pattern(function.name)
    hits = [t for c, n, t in cases.get(function.path, []) if pattern.match(n) and (not cls or c == cls)]
    return TimedTest(function, len(hits), sum(hits)) if hits else None


def master_seconds(functions: list[PytestFunction], durations: dict[str, float]) -> float:
    by_file: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for nodeid, seconds in durations.items():
        path, _, rest = nodeid.partition("::")
        by_file[path].append((rest, seconds))
    total = 0.0
    for function in functions:
        cls, _, name = function.qualname.rpartition("::")
        pattern = re.compile((re.escape(cls) + "::" if cls else "") + case_pattern(name).pattern, re.S)
        total += sum(s for rest, s in by_file.get(function.path, []) if pattern.match(rest))
    return total


def counted(n: int, noun: str, verb: str = "") -> str:
    one = n == 1
    text = f"{n} {noun}{'' if one else 's'}"
    return f"{text} {verb}{'s' if one else ''}" if verb else text


def seconds(value: float) -> str:
    return f"{value:.0f}s" if value >= 10 else f"{value:.1f}s"


def section(added: list[TimedTest], not_run: int, removed: int, removed_seconds: float) -> dict[str, str]:
    total = sum(t.seconds for t in added)
    summary = f"{counted(len(added), 'new test', 'add')} {seconds(total)}"
    if removed_seconds:
        summary += f", {counted(removed, 'removed test')} took {seconds(removed_seconds)}"
    slow = sorted((t for t in added if t.seconds >= WARN_SECONDS), key=lambda t: -t.seconds)
    if not slow:
        return {"status": "ok", "summary": summary, "body": f"No new test takes {seconds(WARN_SECONDS)} or longer."}
    rows = "\n".join(
        f"| `{t.function.path}::{t.function.qualname}` | {t.cases} | {seconds(t.seconds)} |" for t in slow[:LISTED]
    )
    notes = []
    if len(slow) > LISTED:
        notes.append(f"{counted(len(slow) - LISTED, 'more new test', 'take')} {seconds(WARN_SECONDS)} or longer.")
    if not_run:
        notes.append(f"{counted(not_run, 'new test')} did not run in this CI run, so this section leaves them out.")
    body = "\n\n".join(
        [
            f"Each test below takes {seconds(WARN_SECONDS)} or longer in this run, counting all its cases:",
            f"| Test | Cases | Time |\n| --- | --: | --: |\n{rows}",
            *notes,
            "Times from one run can be about 25% off.",
            f"To make a test faster, move it down the [cost ladder]({COST_LADDER}): use fewer cases, "
            "test at a lower level, and use a real service only when the behavior needs it.",
        ]
    )
    return {
        "status": "warn",
        "summary": f"{counted(len(slow), 'new test', 'take')} {seconds(WARN_SECONDS)} or longer, {summary}",
        "body": body,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--junit-dir", type=Path, required=True)
    parser.add_argument("--durations", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    added, removed = changed_test_functions(args.repo, args.base, args.head)
    cases = junit_cases(args.junit_dir)
    timed_added = [t for t in (timed(f, cases) for f in added) if t]
    durations = json.loads(args.durations.read_text()) if args.durations and args.durations.is_file() else {}
    result = section(timed_added, len(added) - len(timed_added), len(removed), master_seconds(removed, durations))
    args.out.write_text(json.dumps(result))


if __name__ == "__main__":
    main()
