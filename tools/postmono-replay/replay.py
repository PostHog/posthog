# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Replays recorded backend CI cases through a candidate planner and checks it never runs less than the old planner.

Each case holds a diff, the facts of the run, the evidence files, and what the old planner (turbo-discover.js)
ran per stage. The replay plans the case for every stage and both full-pass values, expands each plan into
executed (target, variant, file) items, and compares it with the old side where the case records one.
A missing old item is a divergence. An extra item is listed for a reason, and does not fail the replay.
A run whose stage and full-pass value the case has no old answer for still plans, so a planner error shows,
but it is counted as executed, never as clean: only compared runs can pass, and a case with no compared run fails.
A compared run is always one the candidate planned.
A case may accept a missing item as a deliberate change under `accepted_missing`, keyed by stage and item, with
the reason. The report lists every accepted item with its reason, and an accepted item that the candidate runs
again is listed as stale.

Every plan of every case is also checked against the safety floor (floor.py, safety_floor.toml): expectations
written from the design, not from the old planner, so agreement between the two cannot hide a bug they share. A
floor violation fails the case, whether or not the run had an old answer to compare.

The candidate writes no plan on purpose only by exiting 2 with no plan file, the `EXIT_NO_PLAN` contract of
postmono.cli in PostHog/postmono. Any other nonzero exit, a traceback, or an exit 0 without a readable plan fails the
run. A run with no plan fails too, because CI has no full fallback yet. With `--fallback`, which waits for the switch
PR to wire `scheduler --full`, the replay instead plans the fallback's set (every unit less operator skips, every
variant of the floor's suites in full) for that run. A fallback run is compared and checked against the floor, but it
never counts as compared or clean, so a case cannot pass on fallback runs alone.

The replay fails when no case loads, or when the `original` or `generated` tier has no case.

The comparison covers the units and the four Django variants. It does not cover the Django leg that runs against the
native JSON events table (`json-targets` jobs): record.py and oracle.py leave that leg out of the old side, because the
scheduler, not PostMono, decides it. So a clean replay says nothing about that leg, and the scheduler that replaces
turbo-discover.js must be checked against it on its own.

Tiers: `original` cases come from a run whose old side turbo-discover.js reproduced, `rebuilt` cases from a run
it did not, `generated` cases from running turbo-discover.js on a generated diff (oracle.py), and `simulated` cases
are written by hand from reading turbo-discover.js. Only `original` cases come from real CI runs; `generated` cases
compare every stage and both full-pass values, and `simulated` ones show rule coverage only.

The repo keeps only the hand-written cases, in cases/. The generated and recorded cases live in a corpus checkout
outside this repo, under postmono/oracle/ and postmono/recorded/ ($CORPUS below). A case's graph snapshot
(snapshots.py) is read from the `snapshots/` folder beside its --cases folder, or from this tool's snapshots/ when
there is none there. The full gate:

    uv run --no-project tools/postmono-posthog/run.py model --root . --out model.json
    uv run --no-project tools/postmono-replay/replay.py --model model.json \
        --cases tools/postmono-replay/cases \
        --cases $CORPUS/postmono/oracle --cases $CORPUS/postmono/recorded

postmono.toml holds PostHog's decisions only, so the gate plans with the model built from it (`--model`). `--config`
takes a full policy file, such as B1's hand-written one, to compare against.
"""

import sys
import json
import shutil
import tomllib
import argparse
import tempfile
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from case_paths import is_plain_name, is_repo_path
from floor import SafetyFloor
from snapshots import CaseGraph, GraphSnapshots

REPO_ROOT = Path(__file__).resolve().parents[2]
# The postmono package installed in this interpreter, from the pin in the root pyproject.toml.
DEFAULT_CANDIDATE = [sys.executable, "-m", "postmono"]
TIERS = ("original", "rebuilt", "generated", "simulated")
# Recorded CI runs and turbo-discover.js answers for generated diffs: without both, the gate has nothing to stand on.
GATE_TIERS = ("original", "generated")
# How an item that stands for a whole unit or variant is labelled. Items mark it with file=None, so a planned file
# named "*" stays one file.
WHOLE_LABEL = "*"
# postmono.cli (PostHog/postmono) writes no plan and exits with this code when it refuses its inputs.
EXIT_NO_PLAN = 2
TRACEBACK = "Traceback (most recent call last)"
# The subdirectories of a materialized case.
REPO_DIR = "repo"
EVIDENCE_DIR = "evidence"
GIT_ESCAPES = {"\a": "a", "\b": "b", "\t": "t", "\n": "n", "\v": "v", "\f": "f", "\r": "r", '"': '"', "\\": "\\"}


def diff_line(line: str) -> str:
    """A case diff line as git writes it without `-z`, the form the planner reads from a diff file.

    The recorder keeps each path as git's `-z` output gives it, so a path may hold a line feed or a carriage return.
    Written raw, the planner would split it into two lines or refuse it. Quoted the way git quotes it, the planner
    decodes the same path. A path that already starts with a quote was quoted by hand and is kept as written.
    """
    status, _, file = line.partition("\t")
    if file.startswith('"') or not any(ord(char) < 32 or ord(char) == 127 for char in file):
        return line
    escaped = ""
    for char in file:
        if char in GIT_ESCAPES:
            escaped += "\\" + GIT_ESCAPES[char]
        elif ord(char) < 32 or ord(char) == 127:
            escaped += f"\\{ord(char):03o}"
        else:
            escaped += char
    return f'{status}\t"{escaped}"'


@dataclass(frozen=True)
class Item:
    target: str
    variant: str
    # None for the whole unit or variant.
    file: str | None

    def label(self) -> str:
        file = WHOLE_LABEL if self.file is None else self.file
        parts = [self.target, self.variant, file] if self.variant else [self.target, file]
        return ":".join(parts)


class ExecutedSet:
    """What a planner ran: a unit is one whole item, a suite variant is whole or a list of test files."""

    def __init__(self, items: set[Item]) -> None:
        self.items = items

    @classmethod
    def from_plan(cls, plan: dict[str, Any]) -> "ExecutedSet":
        items: set[Item] = set()
        for target, entry in plan["targets"].items():
            if entry["verdict"] != "run":
                continue
            if "variants" not in entry:
                items.add(Item(target, "", None))
                continue
            for variant, decision in entry["variants"].items():
                if decision["run"] == "full":
                    items.add(Item(target, variant, None))
                elif decision["run"] == "subset":
                    items.update(Item(target, variant, file) for file in decision["files"])
        return cls(items)

    @classmethod
    def from_old(cls, old: dict[str, Any]) -> "ExecutedSet":
        items = {Item(unit, "", None) for unit in old.get("units", [])}
        for suite, variants in old.get("suites", {}).items():
            for variant, run in variants.items():
                if run == "full":
                    items.add(Item(suite, variant, None))
                elif isinstance(run, list):
                    items.update(Item(suite, variant, file) for file in run)
        return cls(items)

    def covers(self, item: Item) -> bool:
        return item in self.items or Item(item.target, item.variant, None) in self.items


@dataclass(frozen=True)
class Comparison:
    missing: tuple[str, ...]
    extras: tuple[str, ...]

    @classmethod
    def of(cls, old: ExecutedSet, new: ExecutedSet) -> "Comparison":
        missing = sorted(item.label() for item in old.items if not new.covers(item))
        extras = sorted(item.label() for item in new.items if not old.covers(item))
        return cls(missing=tuple(missing), extras=tuple(extras))


class ExtraReason:
    """Why the candidate runs an item the old planner did not: the obligation kinds on its target, and one witness."""

    @staticmethod
    def of(plan: dict[str, Any], label: str) -> str:
        entry = plan["targets"].get(label.split(":", 1)[0], {})
        obligations = entry.get("obligations", [])
        if not obligations:
            return " + ".join(entry.get("decisions", [])) or "no obligation listed"
        kinds = " + ".join(obligation["kind"] for obligation in obligations)
        witness = obligations[0]["witness"][0] if obligations[0]["witness"] else ""
        return f"{kinds} ({witness})"


class Case:
    def __init__(self, path: Path, snapshots: GraphSnapshots | None = None) -> None:
        self.path = path
        self.data = CaseGraph(snapshots).expanded(json.loads(path.read_text()), path.name)
        self.id = self.data.get("id", path.stem)
        self.tier = self.data.get("tier", "")
        if self.tier not in TIERS:
            raise ValueError(f"{path.name}: tier {self.tier!r} is not one of {', '.join(TIERS)}")
        # materialize() writes these names under a scratch directory, so a `..` or a nested path would write outside it.
        for name in [*self.data["units"], *self.data.get("evidence", {})]:
            if not is_plain_name(name):
                raise ValueError(f"{path.name}: {name!r} is not a plain file or directory name")
        # faults.py writes each diff path under a scratch repo. A quoted path is never written there.
        for line in self.data["diff"]:
            file = line.partition("\t")[2] if isinstance(line, str) else ""
            if not file.startswith('"') and not is_repo_path(file):
                raise ValueError(f"{path.name}: diff line {line!r} names no relative path inside the repo")
        self.facts: dict[str, Any] = self.data["facts"]
        self.old: dict[str, Any] = self.data.get("old", {})
        self.old_after_full_pass: dict[str, Any] = self.data.get("old_after_full_pass", {})
        self.accepted: dict[str, dict[str, str]] = self.data.get("accepted_missing", {})

    def old_for(self, stage: str, full_pass: bool) -> dict[str, Any] | None:
        """`old` holds the answers for the case's own full-pass value, `old_after_full_pass` the other answers."""
        if full_pass == self.facts.get("full_pass", False):
            return self.old.get(stage)
        if full_pass:
            return self.old_after_full_pass.get(stage)
        return None

    def materialize(self, workdir: Path, policy: "Policy", unit_glob: str) -> None:
        """Writes the case as a small repo under `repo/`, the policy and one directory per unit, with the evidence
        under `evidence/` and the diff beside them. The planner refuses evidence from inside its root."""
        repo = workdir / REPO_DIR
        evidence = workdir / EVIDENCE_DIR
        repo.mkdir()
        evidence.mkdir()
        shutil.copy(policy.path, workdir / policy.file_name())
        unit_parent = unit_glob.rsplit("/", 1)[0] if "/" in unit_glob else ""
        for unit in self.data["units"]:
            (repo / unit_parent / unit).mkdir(parents=True, exist_ok=True)
        for name, content in self.data.get("evidence", {}).items():
            if content is not None:
                (evidence / name).write_text(json.dumps(content))
        (workdir / "diff.txt").write_text("".join(diff_line(line) + "\n" for line in self.data["diff"]))


def refused_on_purpose(returncode: int, wrote_plan: bool, stderr: str) -> bool:
    """Whether the candidate wrote no plan on purpose, by the EXIT_NO_PLAN contract.

    A crash writes no plan either, so a traceback on stderr is never a refusal, whatever the exit code.
    """
    return returncode == EXIT_NO_PLAN and not wrote_plan and TRACEBACK not in stderr


@dataclass(frozen=True)
class CandidateAnswer:
    plan: dict[str, Any] | None
    # True only when the candidate refused on purpose: exit EXIT_NO_PLAN, no plan file and no traceback.
    no_plan: bool = False
    error: str = ""


class Candidate:
    def __init__(self, command: list[str]) -> None:
        self.command = command

    def plan(self, workdir: Path, facts: dict[str, Any], policy: "Policy") -> CandidateAnswer:
        name = f"{facts['stage']}-{str(facts.get('full_pass', False)).lower()}"
        facts_file = workdir / f"facts-{name}.json"
        facts_file.write_text(json.dumps(facts))
        out = workdir / f"plan-{name}.json"
        out.unlink(missing_ok=True)
        args = ["pick", "--root", str(workdir / REPO_DIR), policy.flag(), str(workdir / policy.file_name())]
        args += ["--evidence-dir", str(workdir / EVIDENCE_DIR)]
        args += ["--diff-file", str(workdir / "diff.txt"), "--facts", str(facts_file), "--out", str(out)]
        result = subprocess.run([*self.command, *args], capture_output=True, text=True)
        stderr = result.stderr.strip()
        if refused_on_purpose(result.returncode, out.exists(), stderr):
            return CandidateAnswer(None, no_plan=True, error=stderr or f"exit {EXIT_NO_PLAN}")
        if result.returncode != 0:
            return CandidateAnswer(
                None, error=f"the candidate failed with exit {result.returncode}: {stderr[-800:] or 'no output'}"
            )
        if not out.exists():
            return CandidateAnswer(None, error="the candidate exited 0 but wrote no plan")
        try:
            return CandidateAnswer(json.loads(out.read_text()))
        except json.JSONDecodeError as error:
            return CandidateAnswer(None, error=f"the candidate wrote an unreadable plan: {error}")


class FullFallback:
    """What CI is to run when the planner writes no plan: `scheduler --full` lists every unit itself and runs it,
    less operator skips, with every variant of every suite in full. The suites and variants come from the safety
    floor, not from the policy, so a broken config cannot narrow it."""

    def __init__(self, suites: dict[str, list[str]]) -> None:
        self.suites = suites

    def plan(self, case: "Case") -> dict[str, Any]:
        skips = case.facts.get("skips", {}) if isinstance(case.facts.get("skips"), dict) else {}
        targets: dict[str, Any] = {}
        for unit in case.data["units"]:
            targets[unit] = {"verdict": "skipped", "reason": skips[unit]} if unit in skips else {"verdict": "run"}
        for suite, variants in self.suites.items():
            targets[suite] = {"verdict": "run", "variants": {variant: {"run": "full"} for variant in variants}}
        return {"targets": targets, "fallback": True}


def load_policy(path: Path) -> dict[str, Any]:
    """A full policy file (TOML) or a model built from one (JSON), which hold the same tables."""
    return json.loads(path.read_text()) if path.suffix == ".json" else tomllib.loads(path.read_text())


class Policy:
    """What the replay reads from the policy: the stages to plan and the unit glob to lay the case out with.

    A full policy file is TOML; a model built from one is JSON with the same tables. The candidate reads each through
    its own flag, `--config` or `--model`.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.is_model = path.suffix == ".json"
        config = load_policy(path)
        self.stages = [stage["name"] for stage in config.get("stages", [])]
        unit_glob = config.get("units", {}).get("glob", "")
        self.unit_glob = unit_glob if isinstance(unit_glob, str) else unit_glob[0]
        # materialize() makes the unit directories under this glob's parent in a scratch directory.
        if not is_repo_path(self.unit_glob):
            raise ValueError(f"{path}: [units] glob {self.unit_glob!r} is no relative path inside the repo")

    def flag(self) -> str:
        return "--model" if self.is_model else "--config"

    def file_name(self) -> str:
        return "model.json" if self.is_model else "postmono.toml"


class Replay:
    def __init__(
        self, config_path: Path, candidate: Candidate, floor: SafetyFloor | None = None, fallback: bool = False
    ) -> None:
        self.candidate = candidate
        self.policy = Policy(config_path)
        self.floor = floor or SafetyFloor()
        self.fallback = FullFallback(self.floor.suites) if fallback else None
        self.stages = self.policy.stages
        self.unit_glob = self.policy.unit_glob

    def run_case(self, case: Case) -> dict[str, Any]:
        runs: list[dict[str, Any]] = []
        plans: dict[tuple[str, bool], dict[str, Any] | None] = {}
        with tempfile.TemporaryDirectory(prefix="postmono-replay-") as directory:
            workdir = Path(directory)
            case.materialize(workdir, self.policy, self.unit_glob)
            for stage in self.stages:
                for full_pass in (False, True):
                    run, plans[stage, full_pass] = self._run(case, workdir, stage, full_pass)
                    runs.append(run)
        floor = self.floor.check(case.data, plans)
        unknown_stages = sorted((set(case.old) | set(case.old_after_full_pass)) - set(self.stages))
        compared = [run for run in runs if run["compared"]]
        failed = [run for run in runs if ("error" in run and not run["fallback"]) or run.get("missing")]
        return {
            "id": case.id,
            "tier": case.tier,
            "unknown_old_stages": unknown_stages,
            "runs": runs,
            "compared_runs": len(compared),
            "floor": floor,
            "clean": not unknown_stages and bool(compared) and not failed and not floor,
        }

    def _run(
        self, case: Case, workdir: Path, stage: str, full_pass: bool
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        facts = {**case.facts, "stage": stage, "full_pass": full_pass}
        answer = self.candidate.plan(workdir, facts, self.policy)
        run: dict[str, Any] = {"stage": stage, "full_pass": full_pass, "compared": False, "fallback": False}
        if answer.plan is not None:
            return self._compare(case, stage, full_pass, run, answer.plan), answer.plan
        run = {**run, "error": answer.error, "no_plan": answer.no_plan}
        if not answer.no_plan or self.fallback is None:
            return run, None
        plan = self.fallback.plan(case)
        return self._compare(case, stage, full_pass, {**run, "fallback": True}, plan), plan

    def _compare(
        self, case: Case, stage: str, full_pass: bool, run: dict[str, Any], plan: dict[str, Any]
    ) -> dict[str, Any]:
        """Checks the plan against the old answer. Only a run the candidate planned counts as compared."""
        old = case.old_for(stage, full_pass)
        if old is None:
            return run
        comparison = Comparison.of(ExecutedSet.from_old(old), ExecutedSet.from_plan(plan))
        accepted = case.accepted.get(stage, {})
        missing = [item for item in comparison.missing if item not in accepted]
        return {
            **run,
            "compared": not run["fallback"],
            "missing": missing,
            "accepted": {item: why for item, why in sorted(accepted.items()) if item in comparison.missing},
            "stale_accepted": sorted(item for item in accepted if item not in comparison.missing),
            "extras": {item: ExtraReason.of(plan, item) for item in comparison.extras},
        }

    def run(self, cases: list[Case]) -> dict[str, Any]:
        results = [self.run_case(case) for case in cases]
        return {
            "cases": results,
            "summary": {
                tier: self._summarize([result for result in results if result["tier"] == tier]) for tier in TIERS
            },
            "clean": bool(results) and all(result["clean"] for result in results),
        }

    def _summarize(self, results: list[dict[str, Any]]) -> dict[str, int]:
        runs = [run for result in results for run in result["runs"]]
        compared = [run for run in runs if run["compared"]]
        return {
            "cases": len(results),
            "cases_clean": sum(result["clean"] for result in results),
            "cases_uncompared": sum(not result["compared_runs"] for result in results),
            "compared_runs": len(compared),
            "compared_clean_runs": sum(not run["missing"] for run in compared),
            "executed_only_runs": sum(not run["compared"] and "error" not in run for run in runs),
            "no_plan_runs": sum(run.get("no_plan", False) for run in runs),
            "fallback_runs": sum(run["fallback"] for run in runs),
            "candidate_failures": sum("error" in run and not run["no_plan"] for run in runs),
            "missing": sum(len(run.get("missing", [])) for run in runs),
            "accepted": sum(len(run["accepted"]) for run in compared),
            "extras": sum(len(run["extras"]) for run in compared),
            "floor_violations": sum(len(result["floor"]) for result in results),
        }


class ReportPrinter:
    """Prints one section per tier, so recorded CI runs never mix with generated or hand-written cases."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report

    def lines(self) -> list[str]:
        lines: list[str] = []
        for tier in TIERS:
            counts = self.report["summary"][tier]
            gate = " (recorded CI runs)" if tier == "original" else ""
            lines.append(
                f"{tier}{gate}: {counts['cases_clean']}/{counts['cases']} cases clean, "
                f"{counts['cases_uncompared']} cases with no compared run (not clean); "
                f"{counts['compared_clean_runs']}/{counts['compared_runs']} compared runs clean, "
                f"{counts['executed_only_runs']} runs executed without an old answer (not compared), "
                f"{counts['no_plan_runs']} runs with no plan ({counts['fallback_runs']} planned as the full fallback, "
                f"never counted clean), {counts['candidate_failures']} candidate failures; "
                f"{counts['missing']} missing items, {counts['accepted']} accepted, {counts['extras']} extra items, "
                f"{counts['floor_violations']} safety floor violations"
            )
            for case in self.report["cases"]:
                if case["tier"] == tier:
                    lines.extend(f"  {line}" for line in self._case_lines(case))
        return lines

    def _case_lines(self, case: dict[str, Any]) -> list[str]:
        lines = [
            f"{case['id']}: the old side names stage {stage!r}, which the config lacks"
            for stage in case["unknown_old_stages"]
        ]
        if not case["compared_runs"]:
            lines.append(f"{case['id']}: NOT COMPARED: no run has an old answer")
        lines.extend(f"{case['id']}: FLOOR {violation}" for violation in case["floor"])
        for run in case["runs"]:
            where = f"{case['id']} @ {run['stage']} full_pass={str(run['full_pass']).lower()}"
            if "error" in run and not run["no_plan"]:
                lines.append(f"{where}: CANDIDATE FAILED: {run['error']}")
            elif "error" in run:
                fallback = "planned as the full fallback" if run["fallback"] else "no fallback"
                lines.append(f"{where}: no plan ({fallback}): {run['error']}")
            lines.extend(f"{where}: MISSING {item}" for item in run.get("missing", []))
            lines.extend(f"{where}: ACCEPTED {item}: {why}" for item, why in run.get("accepted", {}).items())
            lines.extend(
                f"{where}: STALE ACCEPTED {item}: the candidate runs it now" for item in run.get("stale_accepted", [])
            )
            if run.get("extras"):
                lines.append(f"{where}: {len(run['extras'])} extra items")
        return lines


def snapshots_beside(directory: Path) -> GraphSnapshots:
    """The snapshots of the cases in `directory`: the `snapshots/` folder beside it, so a corpus checkout carries its
    own, or this tool's snapshots/ when there is none."""
    beside = directory.parent / "snapshots"
    return GraphSnapshots(beside) if beside.is_dir() else GraphSnapshots()


def load_cases(directories: list[Path]) -> list[Case]:
    """Every case file under the given directories. A directory that does not exist fails the run."""
    missing = [str(directory) for directory in directories if not directory.is_dir()]
    if missing:
        sys.stdout.write(f"FAILED: no case directory at {', '.join(missing)}\n")
        sys.exit(1)
    cases = []
    for directory in directories:
        snapshots = snapshots_beside(directory)
        cases.extend(Case(path, snapshots) for path in sorted(directory.rglob("*.json")))
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--config", type=Path, help="a full policy file (TOML) the candidate plans with")
    policy.add_argument("--model", type=Path, help="a model built by tools/postmono-posthog (JSON) to plan with")
    parser.add_argument(
        "--cases",
        type=Path,
        action="append",
        required=True,
        help="a directory of case JSON files, searched recursively; repeat it to add the corpus folders",
    )
    parser.add_argument("--out", type=Path, help="write the full report as JSON")
    parser.add_argument("--candidate", nargs="+", help="the planner command (default: the installed postmono package)")
    parser.add_argument(
        "--fallback",
        action="store_true",
        help="plan a run where the candidate exits 2 with no plan as CI's full fallback; only once CI runs one",
    )
    args = parser.parse_args()
    cases = load_cases(args.cases)
    candidate = Candidate(args.candidate or DEFAULT_CANDIDATE)
    report = Replay(args.model or args.config, candidate, fallback=args.fallback).run(cases)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2) + "\n")
    sys.stdout.write("\n".join(ReportPrinter(report).lines()) + "\n")
    empty_tiers = [tier for tier in GATE_TIERS if not report["summary"][tier]["cases"]]
    if empty_tiers:
        directories = ", ".join(str(directory) for directory in args.cases)
        sys.stdout.write(f"FAILED: no {' or '.join(empty_tiers)} case loaded from {directories}\n")
        sys.exit(1)
    sys.exit(0 if report["clean"] else 1)


if __name__ == "__main__":
    main()
