"""Replay merged commits against a runtime test map and compare its selection with snob's.

For each first-parent commit on the replayed branch, the replay diffs the commit against its parent
and selects test files with `tools/runtime_test_selection.py`, whose docstring lists the rules.

Run from the repository root:

    python -m tools.runtime_test_replay --map map.json.gz --commits 200 --output replay.jsonl

Add `--snob` to run snob on each commit in a scratch worktree, and `--durations` to weigh by seconds.
"""

from __future__ import annotations

import re
import csv
import sys
import json
import argparse
import tempfile
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tools.runtime_test_selection import (
    REPO_ROOT,
    BlobReader,
    ChangedPath,
    ImportGraph,
    RuntimeSelection,
    RuntimeSelector,
    RuntimeTestMap,
    SnobSelection,
    changed_paths,
    git,
    hybrid_tests,
    is_backend_path,
)

SNOB_SCRIPT = "tools/snob_backend_test_selection_shadow.py"


class SnobRunner:
    def __init__(self, worktree: Path, python: str) -> None:
        self.worktree = worktree
        self.python = python

    def select(self, parent: str, commit: str) -> SnobSelection:
        try:
            git("checkout", "--quiet", "--detach", "--force", commit, cwd=self.worktree)
            result = subprocess.run(
                ["uv", "run", "--python", self.python, "--script", SNOB_SCRIPT, "--base-ref", parent],
                cwd=self.worktree,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=900,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            return SnobSelection("error", (type(error).__name__,), frozenset())
        if result.returncode != 0:
            return SnobSelection("error", tuple((result.stderr.strip().splitlines() or ["unknown"])[-1:]), frozenset())
        try:
            output = json.loads(result.stdout)
        except ValueError as error:
            return SnobSelection("error", (type(error).__name__,), frozenset())
        return SnobSelection.from_output(output)


def seconds_by_test_file(durations_path: Path | None) -> dict[str, float]:
    if durations_path is None:
        return {}
    totals: dict[str, float] = defaultdict(float)
    for test_id, seconds in json.loads(durations_path.read_text()).items():
        totals[test_id.split("::", 1)[0]] += seconds
    return dict(totals)


@dataclass(frozen=True)
class ReplayCommit:
    sha: str
    parent: str
    subject: str


def replay_commits(branch: str, count: int) -> list[ReplayCommit]:
    lines = git("log", "--first-parent", f"-n{count}", "--format=%H %P%x09%s", branch).splitlines()
    commits = []
    for line in lines:
        hashes, _, subject = line.partition("\t")
        commit, *parents = hashes.split()
        if len(parents) == 1:
            commits.append(ReplayCommit(commit, parents[0], subject))
    return commits


@dataclass(frozen=True)
class GateFailures:
    gate: str
    sha: str
    failed_files: frozenset[str]


def product_test_path(test_file: str, products: str, sha: str, blobs: BlobReader) -> str:
    if not products:
        return test_file
    for product in products.split(","):
        name = re.sub(r"\s*\(\d+/\d+\)$", "", product.strip()).replace("-", "_")
        candidate = f"products/{name}/{test_file}"
        if blobs.read(sha, candidate) is not None:
            return candidate
    return f"unresolved:{test_file}"


def load_ground_truth(path: Path, blobs: BlobReader) -> list[GateFailures]:
    failed: dict[tuple[str, str], set[str]] = defaultdict(set)
    with path.open() as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    for sha in sorted({row["sha"] for row in rows}):
        try:
            git("fetch", "--quiet", "--no-tags", "origin", sha)
        except subprocess.CalledProcessError:
            sys.stderr.write(f"could not fetch {sha}\n")
    for row in rows:
        failed[(row["gate"], row["sha"])].add(product_test_path(row["test_file"], row["products"], row["sha"], blobs))
    return [GateFailures(gate, sha, frozenset(files)) for (gate, sha), files in sorted(failed.items())]


class Replay:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.seconds = seconds_by_test_file(Path(args.durations) if args.durations else None)
        self.total_seconds = sum(self.seconds.values())

    def seconds_of(self, tests: Iterable[str]) -> float:
        return sum(self.seconds.get(test, 0.0) for test in tests)

    def run(self) -> None:
        sys.stderr.write("loading map and import graph\n")
        selector = RuntimeSelector(
            RuntimeTestMap.load(Path(self.args.map)), ImportGraph.build(REPO_ROOT), self.args.global_policy
        )
        if self.args.ground_truth:
            self.score(selector)
            return
        if self.args.fetch:
            remote, _, name = self.args.branch.partition("/")
            git("fetch", "--quiet", "--no-tags", remote, f"{name}:refs/remotes/{remote}/{name}")
        commits = replay_commits(self.args.branch, self.args.commits)
        snob_results = self.run_snob(commits) if self.args.snob else {}
        rows = []
        with Path(self.args.output).open("w") as output:
            for replayed in commits:
                commit, parent, subject = replayed.sha, replayed.parent, replayed.subject
                changed = changed_paths(parent, commit)
                runtime = selector.select(parent, commit, changed)
                row = self.row(commit, subject, changed, runtime, snob_results.get(commit))
                rows.append(row)
                output.write(json.dumps(row, sort_keys=True) + "\n")
        sys.stdout.write(self.summary(rows))

    def score(self, selector: RuntimeSelector) -> None:
        gates = load_ground_truth(Path(self.args.ground_truth), selector.blobs)
        commits = []
        for gate in gates:
            try:
                base = git("merge-base", self.args.branch, gate.sha).strip()
            except subprocess.CalledProcessError:
                sys.stderr.write(f"no merge base for {gate.gate}\n")
                continue
            commits.append(ReplayCommit(gate.sha, base, gate.gate))
        snob_results = self.run_snob(commits)
        bases = {commit.sha: commit.parent for commit in commits}
        totals: Counter[str] = Counter()
        seconds: Counter[str] = Counter()
        with Path(self.args.output).open("w") as output:
            for gate in gates:
                if gate.sha not in bases:
                    continue
                base = bases[gate.sha]
                changed = changed_paths(base, gate.sha)
                runtime = selector.select(base, gate.sha, changed)
                selections = self.scored_selections(runtime, snob_results[gate.sha])
                row: dict[str, Any] = {"gate": gate.gate, "sha": gate.sha, "failed": sorted(gate.failed_files)}
                totals["failed"] += len(gate.failed_files)
                for name, selected in selections.items():
                    missed = sorted(gate.failed_files - selected) if selected is not None else []
                    row[name] = {
                        "mode": "full" if selected is None else "selected",
                        "missed": missed,
                        "seconds": round(self.total_seconds if selected is None else self.seconds_of(selected)),
                    }
                    totals[f"{name}_caught"] += len(gate.failed_files) - len(missed)
                    totals[f"{name}_gates_missed"] += bool(missed)
                    seconds[name] += row[name]["seconds"]
                row["runtime_reasons"] = runtime.reasons
                output.write(json.dumps(row, sort_keys=True) + "\n")
        lines = [f"gates: {len(bases)}, failed test files: {totals['failed']}"]
        for name in ("runtime", "hybrid", "snob"):
            lines.append(
                f"{name}: caught {totals[f'{name}_caught']}/{totals['failed']} failed files, "
                f"missed something in {totals[f'{name}_gates_missed']} gates, {seconds[name]:,} test seconds"
            )
        sys.stdout.write("\n".join(lines) + "\n")

    def scored_selections(self, runtime: RuntimeSelection, snob: SnobSelection) -> dict[str, frozenset[str] | None]:
        strict: frozenset[str] | None = None
        if not runtime.needs_full_run and not any(reason.startswith("non_python:") for reason in runtime.reasons):
            strict = frozenset(runtime.tests)
        return {
            "runtime": strict,
            "hybrid": hybrid_tests(runtime, snob),
            "snob": snob.tests if snob.mode == "selected" else None,
        }

    def run_snob(self, commits: list[ReplayCommit]) -> dict[str, SnobSelection]:
        if not commits:
            return {}
        jobs = max(1, self.args.jobs)
        slices = [commits[index::jobs] for index in range(jobs)]
        results: dict[str, SnobSelection] = {}
        with tempfile.TemporaryDirectory(prefix="snob-replay-") as scratch:
            worktrees: list[Path] = []
            try:
                for index in range(jobs):
                    worktree = Path(scratch) / f"wt-{index}"
                    git("worktree", "add", "--quiet", "--detach", str(worktree), commits[0].sha)
                    worktrees.append(worktree)
                with ProcessPoolExecutor(max_workers=jobs) as pool:
                    for chunk in pool.map(snob_slice, worktrees, slices, [self.args.snob_python] * jobs):
                        results.update(chunk)
            finally:
                for worktree in worktrees:
                    git("worktree", "remove", "--force", str(worktree))
        return results

    def row(
        self,
        commit: str,
        subject: str,
        changed: list[ChangedPath],
        runtime: RuntimeSelection,
        snob: SnobSelection | None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "commit": commit,
            "subject": subject,
            "changed_files": len(changed),
            "backend_changed_files": sum(is_backend_path(change.path) for change in changed),
            "runtime": {
                **{key: value for key, value in asdict(runtime).items() if key != "tests"},
                "needs_full_run": runtime.needs_full_run,
                "needs_snob": bool(runtime.unread_files)
                or any(reason.startswith("non_python:") for reason in runtime.reasons),
                "test_files": len(runtime.tests),
                "seconds": round(self.seconds_of(runtime.tests)),
            },
        }
        if snob is not None:
            row["snob"] = {
                "mode": snob.mode,
                "reasons": list(snob.reasons),
                "test_files": len(snob.tests),
                "seconds": round(self.seconds_of(snob.tests)),
            }
            row["only_runtime"] = sorted(runtime.tests - snob.tests)
            row["only_snob"] = sorted(snob.tests - runtime.tests)
        return row

    def effective_seconds(self, mode: str, seconds: float) -> float:
        return self.total_seconds if mode != "selected" else seconds

    def summary(self, rows: list[dict[str, Any]]) -> str:
        backend_rows = [row for row in rows if row["backend_changed_files"]]
        runtime_modes = Counter(row["runtime"]["mode"] for row in backend_rows)
        reason_kinds = Counter(
            kind for row in backend_rows for kind in {reason.split(":", 1)[0] for reason in row["runtime"]["reasons"]}
        )
        lines = [
            f"commits replayed: {len(rows)}, with backend changes: {len(backend_rows)}",
            f"runtime modes: {dict(runtime_modes)}",
            f"runtime fallback reasons (commits): {dict(reason_kinds)}",
            f"commits with a module-level change: {sum(bool(row['runtime']['module_level_changes']) for row in backend_rows)}",
        ]
        snob_rows = [row for row in backend_rows if "snob" in row]
        if snob_rows:
            lines.append(f"snob modes: {dict(Counter(row['snob']['mode'] for row in snob_rows))}")
            both_selected = [
                row for row in snob_rows if row["runtime"]["mode"] == "selected" and row["snob"]["mode"] == "selected"
            ]
            lines.append(
                f"both selected: {len(both_selected)}; "
                f"runtime picks a file snob skips: {sum(bool(row['only_runtime']) for row in both_selected)}; "
                f"snob picks a file runtime skips: {sum(bool(row['only_snob']) for row in both_selected)}"
            )
            if self.total_seconds:
                runtime_seconds = sum(
                    self.effective_seconds(row["runtime"]["mode"], row["runtime"]["seconds"]) for row in snob_rows
                )
                snob_seconds = sum(
                    self.effective_seconds(row["snob"]["mode"], row["snob"]["seconds"]) for row in snob_rows
                )
                lines.append(
                    f"test seconds over {len(snob_rows)} commits: snob {snob_seconds:,.0f}, runtime {runtime_seconds:,.0f} "
                    f"(fallbacks counted as full runs)"
                )
                hybrid = [self.hybrid_seconds(row) for row in snob_rows]
                lines.append(
                    f"hybrid (runtime for Python, snob added for other files): {sum(seconds for seconds, _ in hybrid):,.0f} "
                    f"test seconds, {sum(mode == 'full' for _, mode in hybrid)} full runs "
                    f"vs snob {sum(row['snob']['mode'] != 'selected' for row in snob_rows)}"
                )
                strict = [self.strict_seconds(row) for row in snob_rows]
                lines.append(
                    f"runtime alone, files no test read select nothing: {sum(seconds for seconds, _ in strict):,.0f} "
                    f"test seconds, {sum(mode == 'full' for _, mode in strict)} full runs; "
                    f"commits with an unread file: {sum(bool(row['runtime']['unread_files']) for row in snob_rows)}"
                )
                lines.append(
                    f"where both narrowed: runtime {sum(row['runtime']['seconds'] for row in both_selected):,} "
                    f"vs snob {sum(row['snob']['seconds'] for row in both_selected):,} test seconds"
                )
        return "\n".join(lines) + "\n"

    def hybrid_seconds(self, row: dict[str, Any]) -> tuple[float, str]:
        runtime = row["runtime"]
        if runtime["needs_full_run"]:
            return self.total_seconds, "full"
        if not runtime["needs_snob"]:
            return runtime["seconds"], "runtime"
        if row["snob"]["mode"] != "selected":
            return self.total_seconds, "full"
        return runtime["seconds"] + self.seconds_of(row["only_snob"]), "union"

    def strict_seconds(self, row: dict[str, Any]) -> tuple[float, str]:
        runtime = row["runtime"]
        if runtime["needs_full_run"] or any(reason.startswith("non_python:") for reason in runtime["reasons"]):
            return self.total_seconds, "full"
        return runtime["seconds"], "runtime"


def snob_slice(worktree: Path, commits: list[ReplayCommit], python: str) -> dict[str, SnobSelection]:
    runner = SnobRunner(worktree, python)
    return {replayed.sha: runner.select(replayed.parent, replayed.sha) for replayed in commits}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--map", required=True, help="Merged runtime map from tools/runtime_test_map.py merge")
    parser.add_argument("--branch", default="origin/master", help="Branch whose first-parent commits to replay")
    parser.add_argument("--commits", type=int, default=200, help="How many first-parent commits to replay")
    parser.add_argument("--fetch", action="store_true", help="Fetch the remote branch before replaying it")
    parser.add_argument(
        "--ground-truth",
        help="TSV of merge queue failures (gate, sha, products, test_file); scores each selector's recall instead",
    )
    parser.add_argument("--output", required=True, help="JSONL file with one row per commit")
    parser.add_argument("--durations", help="A .test_durations file, to weigh selections by test seconds")
    parser.add_argument("--snob", action="store_true", help="Run snob on each commit in scratch worktrees")
    parser.add_argument("--jobs", type=int, default=4, help="Parallel snob worktrees")
    parser.add_argument(
        "--global-policy",
        choices=("full", "reach"),
        default="reach",
        help="For a changed function that ran at import or in a session fixture: request a full run, "
        "or select its tests plus the tests of the files that import its module",
    )
    parser.add_argument(
        "--snob-python", default="3.13", help="Python for snob; its Rust extension has no 3.14 wheel on every platform"
    )
    Replay(parser.parse_args()).run()


if __name__ == "__main__":
    main()
