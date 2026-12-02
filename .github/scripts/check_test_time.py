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
from functools import cache
from pathlib import Path
from statistics import median

from defusedxml import ElementTree

WARN_SECONDS = 10.0
LISTED = 5
RENAME_SIMILARITY = 0.8
TEST_FILE = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
COST_LADDER = "https://github.com/PostHog/posthog/blob/master/.agents/skills/writing-tests/SKILL.md#if-you-write-it-weight-it-down-the-cost-ladder"


@cache
def case_pattern(name: str) -> re.Pattern[str]:
    # pytest ids end in "[...]"; parameterized.expand appends "_<index>" and an optional "_<label>".
    return re.compile(re.escape(name) + r"(\[.*\]|_\d+(_.*)?)?$", re.S)


@dataclass(frozen=True)
class PytestFunction:
    path: str
    qualname: str
    body: str
    # Sibling tests whose names extend this one, such as test_a_2 next to test_a. Their cases also
    # match this test's parameterized.expand pattern, so they are excluded by name.
    longer_siblings: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return self.qualname.rpartition("::")[2]

    @property
    def cls(self) -> str:
        return self.qualname.rpartition("::")[0].rpartition("::")[2]

    def runs_as(self, case_name: str) -> bool:
        return bool(case_pattern(self.name).match(case_name)) and not any(
            case_pattern(sibling).match(case_name) for sibling in self.longer_siblings
        )


@dataclass(frozen=True)
class TimedTest:
    function: PytestFunction
    cases: int
    seconds: float


Cases = dict[str, list[tuple[str, str, float]]]


def git(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, *args], check=True, capture_output=True, text=True, errors="replace"
    ).stdout


def parse_test_functions(source: str, path: str) -> list[PytestFunction]:
    found: list[PytestFunction] = []

    def visit(body: list[ast.stmt], prefix: str) -> None:
        tests = [n for n in body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name.startswith("test")]
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}::")
        for node in tests:
            body_source = ast.unparse(ast.Module(body=node.body, type_ignores=[]))
            longer = tuple(n.name for n in tests if n.name.startswith(f"{node.name}_"))
            found.append(PytestFunction(path, f"{prefix}{node.name}", body_source, longer))

    try:
        visit(ast.parse(source).body, "")
    except (SyntaxError, ValueError, RecursionError):
        return []
    return found


def is_same_test(added: PytestFunction, removed: PytestFunction) -> bool:
    if added.name == removed.name or added.body == removed.body:
        return True
    if added.path != removed.path:
        return False
    matcher = SequenceMatcher(None, added.body, removed.body)
    return matcher.quick_ratio() >= RENAME_SIMILARITY and matcher.ratio() >= RENAME_SIMILARITY


def functions_at(repo: str, rev: str, path: str) -> dict[str, PytestFunction]:
    return {f.qualname: f for f in parse_test_functions(git(repo, "show", f"{rev}:{path}"), path)}


def changed_test_functions(repo: str, base: str, head: str) -> tuple[list[PytestFunction], list[PytestFunction]]:
    added: list[PytestFunction] = []
    removed: list[PytestFunction] = []
    fields = git(repo, "diff", "-z", "--name-status", "--no-renames", base, head).split("\0")
    for status, path in zip(fields[0::2], fields[1::2]):
        if not TEST_FILE.search(path):
            continue
        before = {} if status == "A" else functions_at(repo, base, path)
        after = {} if status == "D" else functions_at(repo, head, path)
        added += [f for name, f in after.items() if name not in before]
        removed += [f for name, f in before.items() if name not in after]
    # Each removed test explains at most one added test, preferring the same class and file.
    unmatched = list(removed)
    new = []
    for function in added:
        candidates = [r for r in unmatched if is_same_test(function, r)]
        if candidates:
            unmatched.remove(min(candidates, key=lambda r: (r.qualname != function.qualname, r.path != function.path)))
        else:
            new.append(function)
    return new, unmatched


def junit_cases(junit_dir: Path) -> Cases:
    """Call time of every case that ran, by file.

    The first case a report runs from a file pays one-time warm-up, such as URL conf and admin
    imports or the first ClickHouse query, so it is capped at the median of the file's other cases
    in that report. A file with one case that runs first in its report is capped at the report's
    median instead. A slow test that runs first in its file is then missed, which keeps the
    section silent rather than wrong.

    A case that ran in several reports, such as another matrix leg or a re-run attempt, counts
    once, at its fastest time.
    """
    fastest: dict[tuple[str, str, str], float] = {}
    for report in junit_dir.rglob("junit-*.xml"):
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
            for cls, name, seconds in ran:
                key = (path, cls, name)
                fastest[key] = min(seconds, fastest.get(key, seconds))
    cases: Cases = defaultdict(list)
    for (path, cls, name), seconds in fastest.items():
        cases[path].append((cls, name, seconds))
    return cases


def timed(function: PytestFunction, cases: Cases) -> TimedTest | None:
    file_cases = cases.get(function.path, [])
    # A test defined on a mixin or base class runs under each subclass's name, never its own.
    is_base_class = all(c != function.cls for c, _, _ in file_cases)
    hits = [t for c, n, t in file_cases if function.runs_as(n) and (is_base_class or c == function.cls)]
    return TimedTest(function, len(hits), sum(hits)) if hits else None


def master_seconds(functions: list[PytestFunction], durations: dict[str, float]) -> float:
    by_file: dict[str, list[tuple[str, str, float]]] = defaultdict(list)
    for nodeid, seconds in durations.items():
        path, _, rest = nodeid.partition("::")
        cls, _, name = rest.rpartition("::")
        by_file[path].append((cls.rpartition("::")[2], name, seconds))
    return sum(s for f in functions for c, n, s in by_file.get(f.path, []) if c == f.cls and f.runs_as(n))


def counted(n: int, noun: str, verb: str = "") -> str:
    one = n == 1
    text = f"{n} {noun}{'' if one else 's'}"
    return f"{text} {verb}{'s' if one else ''}" if verb else text


def code_cell(text: str) -> str:
    # The path comes from the PR, so it must not close the code span or the table cell.
    return text.replace("`", "'").replace("|", "\\|").replace("\n", " ")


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
        f"| `{code_cell(t.function.path)}::{t.function.qualname}` | {t.cases} | {seconds(t.seconds)} |"
        for t in slow[:LISTED]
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
    has_durations = removed and args.durations and args.durations.is_file()
    durations = json.loads(args.durations.read_text()) if has_durations else {}
    result = section(timed_added, len(added) - len(timed_added), len(removed), master_seconds(removed, durations))
    args.out.write_text(json.dumps(result))


if __name__ == "__main__":
    main()
