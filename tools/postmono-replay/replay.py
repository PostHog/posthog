# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Replays recorded backend CI cases through a candidate planner and checks it never runs less than the old planner.

Each case holds a diff, the facts of the run, the evidence files, and what the old planner (turbo-discover.js)
ran per stage. The replay plans the case for every stage and both full-pass values, expands each plan into
executed (target, variant, file) items, and compares it with the old side where the case records one.
A missing old item is a divergence. An extra item is listed for a reason, and does not fail the replay.

Tiers: `original` cases come from a run whose old side turbo-discover.js reproduced, `rebuilt` cases from a run
it did not, and `simulated` cases are written by hand from reading turbo-discover.js. Only `original` cases count
toward the switch gate; the others show rule coverage.

    uv run --no-project tools/postmono-replay/replay.py --config postmono.toml --cases tools/postmono-replay/cases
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

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CANDIDATE = [sys.executable, str(REPO_ROOT / "tools" / "postmono" / "run.py")]
TIERS = ("original", "rebuilt", "simulated")
WHOLE = "*"


@dataclass(frozen=True)
class Item:
    target: str
    variant: str
    file: str

    def label(self) -> str:
        parts = [self.target, self.variant, self.file] if self.variant else [self.target, self.file]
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
                items.add(Item(target, "", WHOLE))
                continue
            for variant, decision in entry["variants"].items():
                if decision["run"] == "full":
                    items.add(Item(target, variant, WHOLE))
                elif decision["run"] == "subset":
                    items.update(Item(target, variant, file) for file in decision["files"])
        return cls(items)

    @classmethod
    def from_old(cls, old: dict[str, Any]) -> "ExecutedSet":
        items = {Item(unit, "", WHOLE) for unit in old.get("units", [])}
        for suite, variants in old.get("suites", {}).items():
            for variant, run in variants.items():
                if run == "full":
                    items.add(Item(suite, variant, WHOLE))
                elif isinstance(run, list):
                    items.update(Item(suite, variant, file) for file in run)
        return cls(items)

    def covers(self, item: Item) -> bool:
        return item in self.items or Item(item.target, item.variant, WHOLE) in self.items


@dataclass(frozen=True)
class Comparison:
    missing: tuple[str, ...]
    extras: tuple[str, ...]

    @classmethod
    def of(cls, old: ExecutedSet, new: ExecutedSet) -> "Comparison":
        missing = sorted(item.label() for item in old.items if not new.covers(item))
        extras = sorted(item.label() for item in new.items if not old.covers(item))
        return cls(missing=tuple(missing), extras=tuple(extras))


class Case:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = json.loads(path.read_text())
        self.id = self.data.get("id", path.stem)
        self.tier = self.data.get("tier", "")
        if self.tier not in TIERS:
            raise ValueError(f"{path.name}: tier {self.tier!r} is not one of {', '.join(TIERS)}")
        self.facts: dict[str, Any] = self.data["facts"]
        self.old: dict[str, Any] = self.data.get("old", {})

    def materialize(self, workdir: Path, config_path: Path, unit_glob: str) -> None:
        """Writes the case as a small repo: the config, one directory per unit, the evidence and the diff."""
        shutil.copy(config_path, workdir / "postmono.toml")
        unit_parent = unit_glob.rsplit("/", 1)[0] if "/" in unit_glob else ""
        for unit in self.data["units"]:
            (workdir / unit_parent / unit).mkdir(parents=True, exist_ok=True)
        for name, content in self.data.get("evidence", {}).items():
            if content is not None:
                (workdir / name).write_text(json.dumps(content))
        (workdir / "diff.txt").write_text("".join(line + "\n" for line in self.data["diff"]))


class Candidate:
    def __init__(self, command: list[str]) -> None:
        self.command = command

    def plan(self, workdir: Path, facts: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        name = f"{facts['stage']}-{str(facts.get('full_pass', False)).lower()}"
        facts_file = workdir / f"facts-{name}.json"
        facts_file.write_text(json.dumps(facts))
        out = workdir / f"plan-{name}.json"
        args = ["pick", "--root", str(workdir), "--diff-file", str(workdir / "diff.txt")]
        args += ["--facts", str(facts_file), "--out", str(out)]
        result = subprocess.run([*self.command, *args], capture_output=True, text=True)
        if result.returncode != 0 or not out.exists():
            return None, (result.stderr.strip() or f"exit {result.returncode}")
        return json.loads(out.read_text()), ""


class Replay:
    def __init__(self, config_path: Path, candidate: Candidate) -> None:
        self.config_path = config_path
        self.candidate = candidate
        config = tomllib.loads(config_path.read_text())
        self.stages = [stage["name"] for stage in config.get("stages", [])]
        unit_glob = config.get("units", {}).get("glob", "")
        self.unit_glob = unit_glob if isinstance(unit_glob, str) else unit_glob[0]

    def run_case(self, case: Case) -> dict[str, Any]:
        runs: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="postmono-replay-") as directory:
            workdir = Path(directory)
            case.materialize(workdir, self.config_path, self.unit_glob)
            for stage in self.stages:
                for full_pass in (False, True):
                    runs.append(self._run(case, workdir, stage, full_pass))
        unknown_stages = sorted(set(case.old) - set(self.stages))
        return {
            "id": case.id,
            "tier": case.tier,
            "unknown_old_stages": unknown_stages,
            "runs": runs,
            "clean": not unknown_stages and all(run["clean"] for run in runs),
        }

    def _run(self, case: Case, workdir: Path, stage: str, full_pass: bool) -> dict[str, Any]:
        facts = {**case.facts, "stage": stage, "full_pass": full_pass}
        plan, error = self.candidate.plan(workdir, facts)
        run: dict[str, Any] = {"stage": stage, "full_pass": full_pass}
        if plan is None:
            return {**run, "clean": False, "error": error}
        recorded = stage in case.old and full_pass == case.facts.get("full_pass", False)
        if not recorded:
            return {**run, "clean": True, "compared": False}
        comparison = Comparison.of(ExecutedSet.from_old(case.old[stage]), ExecutedSet.from_plan(plan))
        return {
            **run,
            "clean": not comparison.missing,
            "compared": True,
            "missing": list(comparison.missing),
            "extras": list(comparison.extras),
        }

    def run(self, cases: list[Case]) -> dict[str, Any]:
        results = [self.run_case(case) for case in cases]
        by_tier = {tier: [result for result in results if result["tier"] == tier] for tier in TIERS}
        return {
            "cases": results,
            "summary": {
                tier: {"cases": len(found), "clean": sum(result["clean"] for result in found)}
                for tier, found in by_tier.items()
            },
            "clean": all(result["clean"] for result in results),
        }


class ReportPrinter:
    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report

    def lines(self) -> list[str]:
        lines: list[str] = []
        for case in self.report["cases"]:
            for stage in case["unknown_old_stages"]:
                lines.append(f"{case['id']}: the old side names stage {stage!r}, which the config lacks")
            for run in case["runs"]:
                where = f"{case['id']} @ {run['stage']} full_pass={str(run['full_pass']).lower()}"
                if "error" in run:
                    lines.append(f"{where}: no plan: {run['error']}")
                    continue
                for item in run.get("missing", []):
                    lines.append(f"{where}: MISSING {item}")
                if run.get("extras"):
                    lines.append(f"{where}: {len(run['extras'])} extra items")
        for tier, counts in self.report["summary"].items():
            lines.append(f"{tier}: {counts['clean']}/{counts['cases']} cases clean")
        return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, required=True, help="the policy file the candidate plans with")
    parser.add_argument("--cases", type=Path, required=True, help="a directory of case JSON files")
    parser.add_argument("--out", type=Path, help="write the full report as JSON")
    parser.add_argument("--candidate", nargs="+", help="the planner command (default: tools/postmono/run.py)")
    args = parser.parse_args()
    cases = [Case(path) for path in sorted(args.cases.glob("*.json"))]
    report = Replay(args.config, Candidate(args.candidate or DEFAULT_CANDIDATE)).run(cases)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2) + "\n")
    sys.stdout.write("\n".join(ReportPrinter(report).lines()) + "\n")
    sys.exit(0 if report["clean"] else 1)


if __name__ == "__main__":
    main()
